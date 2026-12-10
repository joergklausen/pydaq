"""Protocol/CLI tests without a live nephelometer."""
from datetime import datetime, timedelta, timezone
import csv
import json
from pathlib import Path
import struct
import sys
from types import ModuleType, SimpleNamespace
from unittest.mock import MagicMock
import zipfile
import yaml
import pytest

from pydaq.utils import ecotech_ne300_downloader as dl

START = datetime(2024, 7, 1, tzinfo=timezone.utc)
END = START + timedelta(minutes=10)


def packet(typ, words, stamp=0, operation=0, period=60):
    return struct.pack('>BBHIII',typ,operation,0,stamp,period,len(words)//4)+words


def header(*ids):
    return packet(1, struct.pack(f'>{len(ids)}I',*ids))


def data(*values, stamp=1, operation=0):
    return packet(0, struct.pack(f'>{len(values)}f',*values), stamp, operation)


class FakeDriver:
    serial_id=0
    def __init__(self, bodies):
        self.bodies=iter(bodies)
        self.sent: list[bytes] = []
        self._ne300_initialized: bool = False
        self.state = SimpleNamespace(enabled=False)
        self.tcp_host: str = "test"
        self.tcp_port: int = 1
        self.tcp_timeout: float = 5.0
        self.tcp_read_max_bytes: int = 65536
    def _acoem_datetime_to_timestamp(self, value):
        return int((value-START).total_seconds()).to_bytes(4,'big')
    def _acoem_construct_message(self, *, command, payload):
        assert command==7
        return payload
    def _tcp_request(self, request, *, end_marker):
        self.sent.append(request)
        cmd, body=next(self.bodies)
        return bytes([2,0,cmd,3])+len(body).to_bytes(2,'big')+body+b'\x00\x04'
    def _acoem_response_body(self, frame, *, expected_command):
        return frame[2], frame[6:-2]
    def _acoem_timestamp_to_datetime(self, value):
        return START+timedelta(seconds=value)


def fake_query(d, start, end, *, max_packets=dl.MAX_PACKETS, budget=dl.BUDGET_SECONDS):
    return dl._query_packets(d, d._tcp_request, start, end, max_packets=max_packets, budget=budget)


def test_paginated_header_is_retained_and_duplicates_preserved():
    d=FakeDriver([(7,header(4035,4036,2450000)+data(99,3,1.25)),(7,data(88,5,2.5,operation=3)),(7,b'')])
    rows=fake_query(d,START,END)
    assert rows is not None, "Expected a complete CMD7 response"
    assert len(rows)==2
    assert rows[0]['row']['4035']==0
    assert rows[1]['row']['4035']==3
    assert rows[1]['row']['4036']==5
    assert rows[1]['row']['2450000']==2.5
    assert rows[0]['row']['dtm']==rows[1]['row']['dtm']
    assert rows[0]['parameter_ids']==[4035,4036,2450000]
    assert rows[0]['raw_fields_hex']==struct.pack('>fff',99,3,1.25).hex()
    assert [len(p) for p in d.sent]==[8,4,4]
    assert d.sent[1:]==[bytes(4),bytes(4)]


def test_header_changes_and_end_exclusive():
    d=FakeDriver([(7,header(5001)+data(1)),(7,header(5002)+data(2,stamp=599)+data(3,stamp=600)),(7,b'')])
    rows=fake_query(d,START,END)
    assert rows is not None, "Expected a complete CMD7 response"
    assert len(rows)==2
    assert '5001' in rows[0]['row'] and '5002' in rows[1]['row']


def test_empty_and_error_are_distinct():
    assert fake_query(FakeDriver([(7,b'')]),START,END)==[]
    with pytest.raises(RuntimeError,match='instrument error'):
        fake_query(FakeDriver([(0,b'\x00\x01')]),START,END)


def test_partial_packet_sequence_is_never_reported_complete():
    d=FakeDriver([(7,header(5001)+data(1))])
    assert fake_query(d,START,END,max_packets=1) is None


def test_truncated_record_fails():
    with pytest.raises(ValueError):
        dl.decode_packet(b'\x00',None,lambda x:START)
    with pytest.raises(ValueError):
        dl.decode_packet(data(1),None,lambda x:START)


def test_adaptive_split_covers_entire_range_without_overlap():
    def ask(a,b):
        return {'status':'split'} if b-a>timedelta(minutes=5) else {'status':'ok','rows':[]}
    got=list(dl.windows(START,END,timedelta(days=1),ask))
    mid=START+timedelta(minutes=5)
    assert got==[(START,mid,[]),(mid,END,[])]


def test_irreducible_range_fails():
    with pytest.raises(RuntimeError,match='one-second'):
        list(dl.windows(START,START+timedelta(seconds=1),timedelta(days=1),lambda a,b:{'status':'split'}))


def test_save_schema_and_raw(tmp_path):
    d=FakeDriver([(7,header(5001)+data(float('nan'))),(7,header(5002)+data(2)),(7,b'')])
    rows=fake_query(d,START,END)
    assert rows is not None, "Expected a complete CMD7 response"
    dl.save_rows(tmp_path,rows)
    assert len(list(tmp_path.glob('*.csv')))==2
    raw=[json.loads(line) for line in (tmp_path/'raw_records.jsonl').read_text().splitlines()]
    assert raw==rows
    assert raw[0]['row']['5001']=='nan'


def test_worker_mailbox(monkeypatch,tmp_path):
    monkeypatch.setattr(dl,'mailbox',lambda *args:tmp_path)
    monkeypatch.setattr(dl,'query_window',fake_query)
    d=FakeDriver([(7,b'')])
    d._ne300_initialized=True
    d.state=SimpleNamespace(enabled=True)
    d.tcp_host='test'
    d.tcp_port=1
    p=tmp_path/'1.request.json'
    dl.atomic_json(p,{'start':START.isoformat(),'end':END.isoformat(),'expires':dl.time.time()+60})
    dl.service_pending(d)
    assert not p.exists()
    assert dl.read_json(tmp_path/'1.reply.json')=={'status':'ok','rows':[]}


def test_disabled_worker_does_not_connect():
    d=FakeDriver([])
    d._ne300_initialized=True
    d.state=SimpleNamespace(enabled=False)
    dl.service_pending(d)
    assert d.sent==[]


def test_no_running_worker_times_out_without_socket(tmp_path):
    with pytest.raises(TimeoutError,match='No reply'):
        dl.request_window(tmp_path,START,END,0.01)
    assert not list(tmp_path.iterdir())


def recovery_row(stamp: datetime, parameter: str = '5001', value: float = 1.0):
    return {'row': {'dtm': stamp.isoformat(), '4035': 0, '2002': 60, parameter: value},
            'parameter_ids': [int(parameter)], 'raw_fields_hex': struct.pack('>f', value).hex()}


def station_config(tmp_path: Path, fmt: str = 'csv_zip') -> Path:
    config = tmp_path / 'station.yml'
    config.write_text(yaml.safe_dump({'paths': {'root': str(tmp_path / 'station'),
                                               'data': 'observations', 'outbox': 'pending'},
                                     'instruments': {'ne300': {'driver': 'ne300',
                                                                 'output': {'format': fmt}}}}), encoding='utf-8')
    return config


def test_outbox_settings_use_config_paths(tmp_path: Path):
    config = station_config(tmp_path)
    settings = dl.outbox_settings(config, 'ne300')
    assert settings.directory == tmp_path / 'station' / 'pending' / 'ne300'
    assert settings.archive_parent == tmp_path / 'station' / 'observations' / 'ne300' / 'recovered'
    assert settings.output_format == 'csv_zip'
    with pytest.raises(ValueError, match='does not support'):
        dl.outbox_settings(station_config(tmp_path, 'files'), 'ne300')


def test_hourly_split_schema_and_multiple_windows(tmp_path: Path):
    dl.save_hourly_rows(tmp_path, [recovery_row(START), recovery_row(START)], 'ne300', 'run1')
    dl.save_hourly_rows(tmp_path, [recovery_row(START + timedelta(minutes=10)),
                                  recovery_row(START, '5002'),
                                  recovery_row(START + timedelta(hours=1))], 'ne300', 'run1')
    files = sorted(tmp_path.glob('*.csv'))
    assert len(files) == 3
    assert all('-recovered-run1-' in file.name for file in files)
    assert len(list(tmp_path.glob('ne300-2024070100-*.csv'))) == 2
    assert len(list(tmp_path.glob('ne300-2024070101-*.csv'))) == 1
    counts = []
    for file in files:
        with file.open(newline='', encoding='utf-8') as handle:
            rows = list(csv.DictReader(handle))
        counts.append(len(rows))
        assert all(row['dtm'] != 'dtm' for row in rows)
    assert sorted(counts) == [1, 1, 3]


@pytest.mark.parametrize('fmt,extension', [('csv_zip', '.zip'), ('csv', '.csv')])
def test_stage_preserves_live_and_local_files(tmp_path: Path, fmt: str, extension: str):
    settings = dl.outbox_settings(station_config(tmp_path, fmt), 'ne300')
    hourly = tmp_path / 'hourly'
    dl.save_hourly_rows(hourly, [recovery_row(START)], 'ne300', 'run1')
    source = next(hourly.glob('*.csv'))
    settings.directory.mkdir(parents=True)
    live = settings.directory / ('ne300-2024070100' + extension)
    live.write_bytes(b'ordinary live data')
    names = list(dl.stage_hourly_files(hourly, settings))
    assert names == [source.with_suffix(extension).name]
    target = settings.directory / names[0]
    assert live.read_bytes() == b'ordinary live data'
    if fmt == 'csv_zip':
        with zipfile.ZipFile(target) as archive:
            assert archive.namelist() == [source.name]
            assert archive.testzip() is None
            assert archive.read(source.name) == source.read_bytes()
    else:
        assert target.read_bytes() == source.read_bytes()
    assert sorted(settings.directory.iterdir()) == sorted([live, target])
    original = target.read_bytes()
    with pytest.raises(FileExistsError, match='Refusing to overwrite'):
        list(dl.stage_hourly_files(hourly, settings))
    assert target.read_bytes() == original
    target.unlink()  # simulate successful transfer
    assert source.exists()


def test_stage_failure_no_partial_payload(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    settings = dl.outbox_settings(station_config(tmp_path), 'ne300')
    hourly = tmp_path / 'hourly'
    dl.save_hourly_rows(hourly, [recovery_row(START)], 'ne300', 'run1')
    def fail(*args: object) -> None:
        raise OSError('filesystem failure')
    monkeypatch.setattr(dl.os, 'link', fail)
    with pytest.raises(OSError, match='atomically'):
        list(dl.stage_hourly_files(hourly, settings))
    assert not list(settings.directory.iterdir())
    assert len(list(hourly.glob('*.csv'))) == 1


def fake_endpoint(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    module = ModuleType('pydaq.utils.ne300_zero_span_control')
    setattr(module, 'load_endpoint', lambda *args: SimpleNamespace(host='test', port=1, serial_id=0))
    monkeypatch.setitem(sys.modules, module.__name__, module)
    monkeypatch.setattr(dl, 'mailbox', lambda *args: tmp_path / 'mailbox')


def test_cli_outbox_and_manifest(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    config = station_config(tmp_path)
    fake_endpoint(monkeypatch, tmp_path)
    monkeypatch.setattr(dl, 'request_window', lambda *args: {'status': 'ok', 'rows': [recovery_row(START)]})
    settings = dl.outbox_settings(config, 'ne300')
    assert dl.main(['-c', str(config), '--from', '2024-07-01', '--to', '2024-07-02', '--outbox']) == 0
    folder = next(settings.archive_parent.iterdir())
    manifest = dl.read_json(folder / 'manifest.json')
    assert manifest['status'] == 'complete'
    assert manifest['outbox']['status'] == 'complete'
    assert manifest['outbox']['staged_files'] == 1
    assert len(list(settings.directory.glob('*.zip'))) == 1
    assert (folder / 'raw_records.jsonl').exists()
    assert len(list((folder / 'hourly').glob('*.csv'))) == 1


def test_cli_failed_retrieval_does_not_stage(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    config = station_config(tmp_path)
    fake_endpoint(monkeypatch, tmp_path)
    replies = iter([{'status': 'ok', 'rows': [recovery_row(START)]}])
    def ask(*args: object):
        try:
            return next(replies)
        except StopIteration as exc:
            raise RuntimeError('simulated instrument error') from exc
    monkeypatch.setattr(dl, 'request_window', ask)
    settings = dl.outbox_settings(config, 'ne300')
    assert dl.main(['-c', str(config), '--from', '2024-07-01', '--to', '2024-07-03', '--chunk-days', '1', '--outbox']) == 1
    folder = next(settings.archive_parent.iterdir())
    manifest = dl.read_json(folder / 'manifest.json')
    assert manifest['status'] == 'incomplete'
    assert manifest['outbox']['status'] == 'pending'
    assert (folder / 'raw_records.jsonl').exists()
    assert not settings.directory.exists()


def test_cli_stage_failure_retains_complete_download(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    config = station_config(tmp_path)
    fake_endpoint(monkeypatch, tmp_path)
    monkeypatch.setattr(dl, 'request_window', lambda *args: {'status': 'ok', 'rows': [recovery_row(START)]})
    def fail(*args: object) -> None:
        raise OSError('filesystem failure')
    monkeypatch.setattr(dl.os, 'link', fail)
    settings = dl.outbox_settings(config, 'ne300')
    assert dl.main(['-c', str(config), '--from', '2024-07-01', '--to', '2024-07-02', '--outbox']) == 1
    folder = next(settings.archive_parent.iterdir())
    manifest = dl.read_json(folder / 'manifest.json')
    assert manifest['status'] == 'complete'
    assert manifest['outbox']['status'] == 'incomplete'
    assert manifest['outbox']['staged_files'] == 0
    assert len(list((folder / 'hourly').glob('*.csv'))) == 1


def test_cli_empty_retrieval(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    config = station_config(tmp_path)
    fake_endpoint(monkeypatch, tmp_path)
    monkeypatch.setattr(dl, 'request_window', lambda *args: {'status': 'ok', 'rows': []})
    settings = dl.outbox_settings(config, 'ne300')
    assert dl.main(['-c', str(config), '--from', '2024-07-01', '--to', '2024-07-02', '--outbox']) == 0
    folder = next(settings.archive_parent.iterdir())
    manifest = dl.read_json(folder / 'manifest.json')
    assert manifest['outbox']['status'] == 'complete'
    assert manifest['outbox']['staged_files'] == 0
    assert not list(settings.directory.iterdir())


def test_cli_plain_export_unchanged(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    config = station_config(tmp_path)
    fake_endpoint(monkeypatch, tmp_path)
    monkeypatch.setattr(dl, 'request_window', lambda *args: {'status': 'ok', 'rows': [recovery_row(START)]})
    output = tmp_path / 'manual'
    assert dl.main(['-c', str(config), '--from', '2024-07-01', '--to', '2024-07-02', '--output', str(output)]) == 0
    folder = next(output.iterdir())
    assert 'outbox' not in dl.read_json(folder / 'manifest.json')
    assert not (folder / 'hourly').exists()
    assert not dl.outbox_settings(config, 'ne300').directory.exists()


def wire_frame(command: int, body: bytes) -> bytes:
    return bytes([2, 0, command, 3]) + len(body).to_bytes(2, 'big') + body + b'\x00\x04'


def mock_connection(monkeypatch: pytest.MonkeyPatch, chunks: list[bytes]):
    conn = MagicMock()
    conn.__enter__.return_value = conn
    conn.recv.side_effect = chunks
    connect = MagicMock(return_value=conn)
    monkeypatch.setattr(dl.socket, 'create_connection', connect)
    return conn, connect


def test_all_packets_share_one_tcp_session(monkeypatch: pytest.MonkeyPatch):
    negotiation = b'\xff\xfb\x01\xff\xfe\x01\xff\xfb\x03'
    first = wire_frame(7, header(5001) + data(1))
    next_frame = wire_frame(7, data(2, stamp=2))
    last = wire_frame(7, b'')
    # Split negotiation, header and body over multiple TCP recv calls.
    conn, connect = mock_connection(monkeypatch, [negotiation[:3], negotiation[3:] + first[:3],
                                                   first[3:10], first[10:], next_frame, last])
    rows = dl.query_window(FakeDriver([]), START, END)
    assert rows is not None
    assert len(rows) == 2
    connect.assert_called_once_with(('test', 1), timeout=5.0)
    assert [c.args[0] for c in conn.sendall.call_args_list] == [bytes(4) + (600).to_bytes(4, 'big'), bytes(4), bytes(4)]
    conn.__exit__.assert_called_once()


@pytest.mark.parametrize('initial', [True, False])
def test_invalid_parameter_reports_phase_and_does_not_return_partial_data(monkeypatch: pytest.MonkeyPatch, initial: bool):
    error = wire_frame(0, b'\x00\x02')
    chunks = [error] if initial else [wire_frame(7, header(5001) + data(1)), error]
    conn, connect = mock_connection(monkeypatch, chunks)
    phase = 'initial request' if initial else 'continuation 1'
    records = 0 if initial else 1
    with pytest.raises(RuntimeError, match=f'0002.*INVALID_PARAMETER.*{phase}.*{records} records received'):
        dl.query_window(FakeDriver([]), START, END)
    connect.assert_called_once()
    conn.__exit__.assert_called_once()


def test_peer_close_is_not_success(monkeypatch: pytest.MonkeyPatch):
    conn, _ = mock_connection(monkeypatch, [wire_frame(7, header(5001) + data(1)), b''])
    with pytest.raises(RuntimeError, match='continuation 1.*closed the TCP session'):
        dl.query_window(FakeDriver([]), START, END)
    conn.__exit__.assert_called_once()


def test_packet_limit_closes_session_without_accepting_partial_data(monkeypatch: pytest.MonkeyPatch):
    conn, _ = mock_connection(monkeypatch, [wire_frame(7, header(5001) + data(1))])
    assert dl.query_window(FakeDriver([]), START, END, max_packets=1) is None
    assert conn.sendall.call_count == 1
    conn.__exit__.assert_called_once()
