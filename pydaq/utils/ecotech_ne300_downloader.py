"""Cooperative NE300 historical download through the running pydaq worker.

The CLI never connects to the instrument. The NE300 worker handles a bounded
CMD7 transaction after live acquisition. Install the accompanying driver hook.

python -m pydaq.utils.ecotech_ne300_downloader -c pydaq/configs/mkn.yml --from 2026-07-01 --to 2026-07-03 --outbox
"""
from __future__ import annotations

import argparse
import csv
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import hashlib
import json
import logging
import math
import os
import re
import shutil
import socket
from pathlib import Path
import struct
import tempfile
import time
import uuid
import zipfile
from typing import Any, Iterable, Iterator, Mapping

import yaml

UTC = timezone.utc
EPOCH = datetime(2000, 1, 1, tzinfo=UTC)
LOG = logging.getLogger(__name__)
MAX_PACKETS = 16
BUDGET_SECONDS = 2.0  # checked between requests; a single I/O can take longer
REQUEST_TTL = 120


def utc(value):
    dt = datetime.fromisoformat(value.replace('Z', '+00:00'))
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC).replace(microsecond=0)


def mailbox(host, port, serial_id):
    # Same OS account and temp directory as the running acquisition process.
    key = hashlib.sha256(f'{host.strip().lower()}:{port}:{serial_id}'.encode()).hexdigest()[:24]
    root = Path(tempfile.gettempdir()) / 'pydaq-ne300-download' / key
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    return root


def atomic_json(path, value):
    tmp = path.with_name(f'.{path.name}.{uuid.uuid4().hex}.tmp')
    try:
        with tmp.open('x', encoding='utf-8') as f:
            json.dump(value, f, allow_nan=False, separators=(',', ':'))
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def read_json(path):
    with path.open(encoding='utf-8') as f:
        return json.load(f)


def decode_packet(body, parameters, decode_time):
    """Decode a CMD7 body, retaining the header across packet boundaries.

    All raw field words are additionally saved as hex, to preserve exact
    instrument data even if a parameter's numeric interpretation changes.
    CSV values follow the existing pydaq CMD7 float convention.
    """
    rows = []
    offset = 0
    while offset < len(body):
        if len(body) - offset < 16:
            raise ValueError('truncated CMD7 record header')
        typ, operation, _, stamp, period, count = struct.unpack_from('>BBHIII', body, offset)
        end = offset + 16 + count * 4
        if count > 500 or end > len(body):
            raise ValueError('invalid or truncated CMD7 record')
        fields = body[offset + 16:end]
        if typ == 1:
            parameters = list(struct.unpack(f'>{count}I', fields))
        elif typ == 0:
            if parameters is None or len(parameters) != count:
                raise ValueError('CMD7 record has no matching parameter header')
            dt = decode_time(stamp)
            row = {'dtm': dt.isoformat(), '4035': operation, '2002': period}
            for i, parameter in enumerate(parameters):
                key = str(parameter)
                if parameter <= 0 or key in row:
                    continue
                value = struct.unpack_from('>f', fields, i * 4)[0]
                row[key] = value if math.isfinite(value) else str(value)
            rows.append({'row': row, 'parameter_ids': parameters.copy(), 'raw_fields_hex': fields.hex()})
        else:
            raise ValueError(f'unsupported CMD7 record type {typ}')
        offset = end
    return parameters, rows


@contextmanager
def historical_session(driver):
    """Keep one TCP connection open for the entire bounded CMD7 transaction.

    Read by frame length, not EOT byte, and remove only leading Telnet
    negotiation bytes. A new session is created for each independent window.
    This is called exclusively on the existing acquisition worker.
    """
    negotiation = b'\xff\xfb\x01\xff\xfe\x01\xff\xfb\x03'
    timeout = float(driver.tcp_timeout)
    maximum = int(driver.tcp_read_max_bytes)
    with socket.create_connection((driver.tcp_host, driver.tcp_port), timeout=timeout) as conn:
        buffered = bytearray()

        def exchange(request: bytes, *, end_marker: bytes = b'\x04') -> bytes:
            del end_marker
            deadline = time.monotonic() + timeout
            conn.settimeout(timeout)
            conn.sendall(request)
            while True:
                if buffered.startswith(negotiation):
                    del buffered[:len(negotiation)]
                # Negotiation may itself be split across TCP reads.
                if buffered and buffered[0] != 2:
                    if not negotiation.startswith(buffered):
                        raise ValueError('Unexpected CMD7 stream prefix')
                elif len(buffered) >= 6:
                    length = 8 + int.from_bytes(buffered[4:6], 'big')
                    if length > maximum:
                        raise ValueError(f'CMD7 frame exceeds read_max_bytes={maximum}')
                    if len(buffered) >= length:
                        frame = bytes(buffered[:length])
                        del buffered[:length]
                        return frame
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError('CMD7 response deadline exceeded')
                conn.settimeout(remaining)
                chunk = conn.recv(4096)
                if not chunk:
                    raise ConnectionError('NE300 closed the TCP session before a complete CMD7 reply')
                buffered.extend(chunk)
        yield exchange


def query_window(driver, start, end, *, max_packets=MAX_PACKETS, budget=BUDGET_SECONDS):
    """Read one bounded window on one TCP session; None means split.

    A protocol error is never interpreted as an empty archive or completion.
    """
    with historical_session(driver) as exchange:
        return _query_packets(driver, exchange, start, end, max_packets=max_packets, budget=budget)


def _query_packets(driver, exchange, start, end, *, max_packets, budget):
    payload = driver._acoem_datetime_to_timestamp(start) + driver._acoem_datetime_to_timestamp(end)
    parameters = None
    rows = []
    deadline = time.monotonic() + budget
    for index in range(max_packets):
        if index and time.monotonic() >= deadline:
            return None
        phase = 'initial request' if index == 0 else f'continuation {index}'
        context = f'{phase}; range [{start.isoformat()}, {end.isoformat()}); {len(rows)} records received'
        request = driver._acoem_construct_message(command=7, payload=payload)
        try:
            frame = exchange(request, end_marker=b'\x04')
            if len(frame) < 8 or frame[1] != driver.serial_id:
                raise ValueError('unexpected CMD7 response serial ID or frame length')
            command, body = driver._acoem_response_body(frame, expected_command=7)
        except (OSError, ValueError) as exc:
            raise RuntimeError(f'CMD7 {context}: {exc}') from exc
        if command != 7:
            code = int.from_bytes(body, 'big') if len(body) == 2 else None
            description = {0: 'checksum failed', 1: 'invalid command', 2: 'INVALID_PARAMETER',
                           3: 'invalid message length', 8: 'media not connected',
                           9: 'media busy'}.get(code, 'unknown error')
            raise RuntimeError(f'CMD7 instrument error: {body.hex()} ({description}); {context}')
        if not body:
            return [r for r in rows if start <= utc(r['row']['dtm']) < end]
        parameters, decoded = decode_packet(body, parameters, driver._acoem_timestamp_to_datetime)
        rows.extend(decoded)
        payload = b'\x00\x00\x00\x00'
    # A later initial command supersedes the incomplete transaction. Do not
    # retain a partial window or send a separate cancel command.
    return None


def service_pending(driver):
    """Called only by NE300.append_record after a successful live cycle."""
    if not driver._ne300_initialized or not driver.state.enabled:
        return
    root = mailbox(driver.tcp_host, driver.tcp_port, driver.serial_id)
    # At most one job per acquisition tick; the oldest request gets priority.
    for path in sorted(root.glob('*.request.json'), key=lambda p: p.name):
        reply = path.with_name(path.name.replace('.request.json', '.reply.json'))
        try:
            req = read_json(path)
            if time.time() > float(req['expires']):
                path.unlink(missing_ok=True)
                continue
            start, end = utc(req['start']), utc(req['end'])
            if not EPOCH <= start < end <= datetime.now(UTC) or end-start > timedelta(days=31):
                raise ValueError('invalid historical range')
            rows = query_window(driver, start, end)
            result = {'status': 'split'} if rows is None else {'status': 'ok', 'rows': rows}
        except Exception as exc:
            result = {'status': 'error', 'error': str(exc)}
            LOG.warning('NE300 historical download request failed: %s', exc)
        # If CLI timed out/was interrupted, do not leave an orphan reply.
        if path.exists():
            atomic_json(reply, result)
        path.unlink(missing_ok=True)
        return


def request_window(root, start, end, wait_seconds):
    token = f'{time.time_ns()}-{uuid.uuid4().hex}'
    request = root / f'{token}.request.json'
    reply = root / f'{token}.reply.json'
    atomic_json(request, {'start': start.isoformat(), 'end': end.isoformat(), 'expires': time.time()+wait_seconds})
    try:
        deadline = time.monotonic() + wait_seconds
        while time.monotonic() < deadline:
            if reply.exists():
                result = read_json(reply)
                if result['status'] == 'error':
                    raise RuntimeError(result['error'])
                if result['status'] not in ('ok', 'split'):
                    raise RuntimeError('unknown worker reply')
                return result
            time.sleep(0.2)
        raise TimeoutError('No reply from NE300 worker. Check that patched pydaq is running under the same OS account and uses the same temp directory.')
    finally:
        request.unlink(missing_ok=True)
        reply.unlink(missing_ok=True)


def windows(start, end, chunk, ask):
    """Yield verified complete non-overlapping windows; split dense ranges."""
    cursor = start
    while cursor < end:
        stop = min(cursor + chunk, end)
        stack = [(cursor, stop)]
        while stack:
            a, b = stack.pop()
            result = ask(a, b)
            if result['status'] == 'split':
                seconds = int((b-a).total_seconds())
                if seconds <= 1:
                    raise RuntimeError(f'Cannot completely retrieve one-second range at {a.isoformat()}')
                mid = a + timedelta(seconds=seconds//2)
                stack.extend([(mid, b), (a, mid)])
            else:
                yield a, b, result['rows']
        cursor = stop


def save_rows(folder, rows):
    """Append to schema-specific CSVs and preserve raw words in JSONL."""
    if not rows:
        return
    with (folder / 'raw_records.jsonl').open('a', encoding='utf-8') as raw:
        for item in rows:
            raw.write(json.dumps(item, allow_nan=False, separators=(',', ':'))+'\n')
    groups = {}
    for item in rows:
        row = dict(item['row'])
        row['dtm'] = utc(row['dtm']).strftime('%Y-%m-%d %H:%M:%S')
        fields = tuple(row)
        groups.setdefault(fields, []).append(row)
    for fields, records in groups.items():
        key = hashlib.sha256(','.join(fields).encode()).hexdigest()[:16]
        path = folder / f'ne300-{key}.csv'
        new = not path.exists()
        with path.open('a', newline='', encoding='utf-8') as handle:
            writer = csv.DictWriter(handle, fieldnames=fields)
            if new:
                writer.writeheader()
            writer.writerows(records)


@dataclass(frozen=True)
class OutboxSettings:
    directory: Path
    archive_parent: Path
    output_format: str
    outbox_root: Path


def outbox_settings(config_path: Path, instrument: str) -> OutboxSettings:
    """Resolve the same paths and output format as pydaq's config handler.

    Read only the relevant YAML fields, like load_endpoint; never initialize
    another Instrument or transfer manager.
    """
    if not re.fullmatch(r"[A-Za-z0-9_-]+", instrument):
        raise ValueError('Invalid instrument name for outbox staging')
    config = yaml.safe_load(config_path.expanduser().read_text(encoding='utf-8'))
    if not isinstance(config, dict):
        raise ValueError('Station configuration must be a mapping')
    paths = config.get('paths')
    if not isinstance(paths, dict) or not paths.get('root'):
        raise ValueError('--outbox requires paths.root in the station configuration')
    instruments = config.get('instruments')
    if not isinstance(instruments, dict):
        raise ValueError('Missing instruments configuration')
    item = instruments.get(instrument)
    if not isinstance(item, dict) or str(item.get('driver', '')).lower() != 'ne300':
        raise ValueError(f'Instrument {instrument!r} must use driver: ne300')
    if not item.get('enabled', True):
        raise ValueError(f'Instrument {instrument!r} is disabled')
    output = item.get('output') or {}
    if not isinstance(output, dict):
        raise ValueError('Instrument output configuration must be a mapping')
    fmt = str(output.get('format', 'csv_zip')).lower()
    if fmt not in {'csv', 'csv_zip'}:
        raise ValueError(f'--outbox does not support output.format={fmt!r}; expected csv or csv_zip')
    root = Path(str(paths['root'])).expanduser().resolve()
    outbox_root = (root / str(paths.get('outbox', 'outbox'))).resolve()
    data_root = (root / str(paths.get('data', 'data'))).resolve()
    name = instrument.lower()  # pydaq's config loader normalizes instrument keys
    return OutboxSettings(outbox_root / name, data_root / name / 'recovered', fmt, outbox_root)


def save_hourly_rows(
    directory: Path, rows: Iterable[Mapping[str, Any]], instrument: str, run_id: str,
) -> None:
    """Append verified windows to recovery-only hourly CSVs, one per schema.

    These paths are never the ordinary acquisition paths. Windows may split
    inside an hour; append to the same file until the entire download is done.
    Preserve duplicate timestamps, e.g. different operating states.
    """
    directory.mkdir(parents=True, exist_ok=True)
    groups: dict[tuple[str, tuple[str, ...]], list[dict[str, Any]]] = {}
    for item in rows:
        row = dict(item['row'])
        stamp = utc(row['dtm'])
        row['dtm'] = stamp.strftime('%Y-%m-%d %H:%M:%S')
        fields = tuple(row)
        groups.setdefault((stamp.strftime('%Y%m%d%H'), fields), []).append(row)
    for (hour, fields), records in groups.items():
        schema = hashlib.sha256(','.join(fields).encode()).hexdigest()[:16]
        path = directory / f'{instrument.lower()}-{hour}-recovered-{run_id}-{schema}.csv'
        new = not path.exists()
        with path.open('a', encoding='utf-8', newline='') as handle:
            writer = csv.DictWriter(handle, fieldnames=fields)
            if new:
                writer.writeheader()
            writer.writerows(sorted(records, key=lambda row: row['dtm']))


def stage_hourly_files(directory: Path, settings: OutboxSettings) -> Iterator[str]:
    """Publish complete files atomically, without ever replacing a destination.

    The transfer handler scans only direct files in the instrument outbox.
    Build the payload in a temporary subdirectory on the same filesystem and
    publish it via an exclusive hard link (supported by NTFS and normal Linux
    filesystems). If publication fails, keep the recovery CSV for later use.
    """
    settings.directory.mkdir(parents=True, exist_ok=True)
    if settings.output_format not in {'csv', 'csv_zip'}:
        raise ValueError(f'Unsupported outbox format {settings.output_format!r}')
    with tempfile.TemporaryDirectory(prefix='.ne300-recovery-', dir=settings.directory) as tmp:
        work = Path(tmp)
        for source in sorted(directory.glob('*.csv')):
            if settings.output_format == 'csv_zip':
                payload = work / source.with_suffix('.zip').name
                with zipfile.ZipFile(payload, 'x', compression=zipfile.ZIP_DEFLATED) as archive:
                    archive.write(source, arcname=source.name)
            else:
                payload = work / source.name
                shutil.copyfile(source, payload)
            destination = settings.directory / payload.name
            try:
                # Unlike replace(), link() fails if the destination exists,
                # even if another process created it since the last check.
                os.link(payload, destination)
            except FileExistsError as exc:
                raise FileExistsError(f'Refusing to overwrite existing outbox file: {destination}') from exc
            except OSError as exc:
                raise OSError(f'Cannot publish {destination} atomically (requires hard-link support): {exc}') from exc
            finally:
                payload.unlink(missing_ok=True)
            yield destination.name


def main(argv=None):
    from pydaq.utils.ecotech_ne300_zero_span_control import load_endpoint
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('-c', '--config', type=Path, required=True)
    parser.add_argument('--instrument', default='ne300')
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument('--all', action='store_true', help='2000-01-01 UTC through invocation time')
    group.add_argument('--from', dest='start', type=utc, help='inclusive UTC start')
    parser.add_argument('--to', type=utc, help='exclusive UTC end; default now')
    parser.add_argument('--output', type=Path, help='parent directory for the retained download (default: ne300_downloads, or configured data/<instrument>/recovered with --outbox)')
    parser.add_argument('--outbox', action='store_true', help='stage recovered hourly CSV/ZIP files using the configured instrument outbox, retaining the local recovery archive')
    parser.add_argument('--chunk-days', type=int, default=30, choices=range(1,32), metavar='1..31')
    parser.add_argument('--wait-seconds', type=int, default=REQUEST_TTL, help='worker reply timeout per range')
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format='%(levelname)s %(message)s')
    now = datetime.now(UTC).replace(microsecond=0)
    start = EPOCH if args.all else args.start
    end = args.to or now
    if args.all and args.to is not None:
        parser.error('--all cannot be combined with --to')
    if not EPOCH <= start < end <= now or args.wait_seconds <= 0:
        parser.error('require 2000-01-01 <= start < end <= now and positive wait')
    retrieval_complete = False
    manifest: dict[str, Any] = {}
    folder: Path | None = None
    try:
        endpoint = load_endpoint(args.config, args.instrument)
        settings = outbox_settings(args.config, args.instrument) if args.outbox else None
        output_arg: Path | None = args.output
        parent: Path = (
            output_arg if output_arg is not None
            else settings.archive_parent if settings is not None
            else Path('ne300_downloads')
        )
        parent = parent.expanduser().resolve()
        if settings and parent.is_relative_to(settings.outbox_root):
            raise ValueError('Keep --output outside the outbox; --outbox stages only completed hourly payloads')
        root = mailbox(endpoint.host, endpoint.port, endpoint.serial_id)
        run_id = uuid.uuid4().hex[:16]
        run_folder: Path = parent / f'ne300-{now:%Y%m%dT%H%M%SZ}-{run_id}'
        run_folder.mkdir(parents=True, exist_ok=False)
        folder = run_folder
        manifest = {'requested_start': start.isoformat(), 'requested_end': end.isoformat(), 'complete_through_exclusive': start.isoformat(), 'records': 0, 'status': 'incomplete', 'instrument': args.instrument}
        if settings:
            manifest['outbox'] = {'directory': str(settings.directory), 'format': settings.output_format,
                                  'status': 'pending', 'staged_files': 0}
            LOG.info('Outbox: %s (%s)', settings.directory, settings.output_format)
        atomic_json(run_folder / 'manifest.json', manifest)
        LOG.info('Download folder: %s', run_folder.resolve())
        for a, b, rows in windows(start, end, timedelta(days=args.chunk_days), lambda x,y: request_window(root,x,y,args.wait_seconds)):
            save_rows(run_folder, rows)
            if settings and rows:
                save_hourly_rows(run_folder / 'hourly', rows, args.instrument, run_id)
            manifest['complete_through_exclusive'] = b.isoformat()
            manifest['records'] += len(rows)
            atomic_json(run_folder / 'manifest.json', manifest)
            LOG.info('%s to %s: %d records (total %d)', a.isoformat(), b.isoformat(), len(rows), manifest['records'])
        manifest['status'] = 'complete'
        atomic_json(run_folder / 'manifest.json', manifest)
        retrieval_complete = True
        if settings:
            manifest['outbox']['status'] = 'staging'
            atomic_json(run_folder / 'manifest.json', manifest)
            for name in stage_hourly_files(run_folder / 'hourly', settings):
                manifest['outbox']['staged_files'] += 1
                manifest['outbox']['last_staged'] = name
                atomic_json(run_folder / 'manifest.json', manifest)
            manifest['outbox']['status'] = 'complete'
            atomic_json(run_folder / 'manifest.json', manifest)
            LOG.info('Staged %d recovered files for normal pydaq transfer', manifest['outbox']['staged_files'])
        LOG.info('Complete: %d records in %s', manifest['records'], run_folder.resolve())
        return 0
    except (KeyboardInterrupt, Exception) as exc:
        if retrieval_complete:
            # Retrieval and staging are separate outcomes. Keep the verified
            # archive even if publication was interrupted or failed.
            if folder is not None and 'outbox' in manifest:
                manifest['outbox']['status'] = 'incomplete'
                manifest['outbox']['error'] = str(exc) or type(exc).__name__
                try:
                    atomic_json(folder / 'manifest.json', manifest)
                except OSError as manifest_error:
                    LOG.error('Cannot update staging manifest: %s', manifest_error)
            LOG.error('Download complete, outbox staging incomplete: %s; local recovery archive: %s',
                      str(exc) or type(exc).__name__, folder)
        elif isinstance(exc, KeyboardInterrupt):
            LOG.warning('Interrupted; completed windows remain in output folder')
        else:
            if folder is not None and manifest:
                manifest['error'] = str(exc)
                try:
                    atomic_json(folder / 'manifest.json', manifest)
                except OSError as manifest_error:
                    LOG.error('Cannot update recovery manifest: %s', manifest_error)
            LOG.error('Download incomplete: %s', exc)
        return 130 if isinstance(exc, KeyboardInterrupt) else 1


if __name__ == '__main__':
    raise SystemExit(main())
