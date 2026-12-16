"""Read-only timing projections over the append-only state journal.

System time is stage wall time (including tool/model waits), never CPU time.
Unknown history stays unknown; overlapping intervals are unioned for totals.
"""
from __future__ import annotations

import csv
from datetime import datetime, timezone
import io
from typing import Any


def _date(value):
    try:
        result = datetime.fromisoformat(str(value).replace('Z', '+00:00'))
        return result.astimezone(timezone.utc) if result.tzinfo else None
    except (ValueError, TypeError):
        return None


def _iso(value):
    parsed = _date(value)
    return parsed.isoformat() if parsed else None


def _union(intervals):
    merged = []
    for start, end in sorted(intervals):
        if merged and start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(end, merged[-1][1]))
        else:
            merged.append((start, end))
    return merged


def _seconds(intervals):
    return round(sum((end-start).total_seconds() for start, end in _union(intervals)), 6)


def build_timing_report(snapshot: dict[str, Any], *, as_of: str | None = None) -> dict[str, Any]:
    now = _date(as_of) if as_of else datetime.now(timezone.utc)
    if now is None:
        raise ValueError('as_of must contain a timezone')
    task = snapshot['task']
    gate_types = {gate['id']: gate.get('gate_type') for gate in task.get('workflow_snapshot', {}).get('gates', [])}
    events = sorted(snapshot['events'], key=lambda row: row['sequence'])
    grouped = {}
    gaps = set()
    terminal_at = None
    terminal_states = {'completed', 'cancelled'}
    current_runs = {row['stage_run_id']: row for row in snapshot.get('current_stage_runs', [])}
    last_task_status = None
    epoch_bounds = {}
    previous_epoch = None
    for event in events:
        if event['source'] == 'legacy_snapshot':
            gaps.add('Pre-ledger history may omit overwritten executions or retries.')
        if event['entity_type'] == 'task':
            data = event['data']
            state = data.get('status')
            epoch = data.get('execution_epoch', 1)
            event_time = _date(data.get('updated_at')) or _date(event['recorded_at'])
            if epoch != previous_epoch:
                if previous_epoch in epoch_bounds and event['source'] == 'live':
                    epoch_bounds[previous_epoch]['end'] = event_time
                if event['source'] == 'live' and (previous_epoch is not None or event['event_type'] == 'insert'):
                    epoch_bounds[epoch] = {'start': _date(data.get('created_at')) if event['event_type'] == 'insert' else event_time, 'end': None}
                previous_epoch = epoch
            if epoch in epoch_bounds:
                if state in terminal_states and last_task_status != state:
                    epoch_bounds[epoch]['end'] = event_time
                elif state not in terminal_states:
                    epoch_bounds[epoch]['end'] = None
            if state in terminal_states and last_task_status != state:
                terminal_at = _date(data.get('updated_at')) if event['source'] == 'live' else None
            elif state not in terminal_states:
                terminal_at = None
            last_task_status = state
        else:
            grouped.setdefault((event['entity_type'], event['entity_id']), []).append(event)
    if task['status'] in terminal_states and terminal_at is None:
        gaps.add('Task completion time is unavailable; updated_at is not used as a substitute.')
    records = []
    for (kind, ident), history in grouped.items():
        segments = []
        for event in history:
            data = event['data']
            start_key = 'started_at' if kind == 'stage_run' else 'opened_at'
            previous = segments[-1]['data'] if segments else None
            reopened = previous and ((kind == 'stage_run' and previous.get('status') != 'running' and data.get('status') == 'running') or (kind == 'gate' and previous.get('status') != 'open' and data.get('status') == 'open'))
            if not previous or previous.get(start_key) != data.get(start_key) or reopened:
                segments.append(dict(event, legacy=event['source'] == 'legacy_snapshot'))
            else:
                legacy = segments[-1]['legacy']
                segments[-1] = dict(event, legacy=legacy)
        for number, event in enumerate(segments, 1):
            data = event['data']
            status = data.get('status', 'unknown')
            start = _date(data.get('started_at' if kind == 'stage_run' else 'opened_at'))
            end = _date(data.get('finished_at' if kind == 'stage_run' else 'resolved_at'))
            ongoing = status == ('running' if kind == 'stage_run' else 'open')
            issue = None
            gate_type = data.get('gate_type') or gate_types.get(data.get('gate_id'))
            record_kind = 'system' if kind == 'stage_run' else ('human_wait' if gate_type in {'manual_review', 'manual_publish'} else 'automated_gate' if gate_type == 'automated' else 'unclassified_gate')
            warning = 'Gate type unavailable; interval not attributed to human waiting.' if record_kind == 'unclassified_gate' else None
            if event['event_type'] == 'delete':
                ongoing = False
                end = _date(event['recorded_at'])
            if kind == 'stage_run' and status in {'expired', 'in_doubt'}:
                warning = 'Worker completion is unverified; interval is bounded by last recorded lease, not actual CPU execution.'
                lease_end = _date(data.get('lease_expires_at'))
                if lease_end:
                    end = min(end, lease_end) if end else lease_end
            if kind == 'stage_run' and ongoing and number == len(segments):
                canonical = current_runs.get(ident, {})
                lease = _date(canonical.get('lease_expires_at') if canonical.get('started_at') == data.get('started_at') else data.get('lease_expires_at'))
                if lease and lease < now:
                    ongoing = False
                    end = lease
                    warning = 'Lease expired; duration capped at last observed lease expiry, worker completion unverified.'
            if not end and not ongoing and event['source'] == 'live':
                # A terminal journal transition is evidence of closure, unlike updated_at.
                end = _date(data.get('lease_expires_at')) if kind == 'stage_run' and status == 'expired' else _date(event['recorded_at'])
            if ongoing and number < len(segments):
                ongoing = False
                issue = 'Execution was replaced without a recorded end.'
            if ongoing and task['status'] in terminal_states:
                ongoing = False
                issue = 'Open interval on a terminal task has no verified end.'
            effective_end = now if ongoing else end
            if not start or not effective_end or effective_end < start or start > now or (end and end > now):
                issue = issue or 'Missing or invalid interval boundary.'
            if issue or warning:
                gaps.add(issue or warning)
            records.append(dict(kind=record_kind,record_id=ident,stage_id=data.get('stage_id'),gate_id=data.get('gate_id'),execution_epoch=data.get('execution_epoch',1),attempt_number=data.get('attempt_number'),segment_number=number,status=status,started_at=start.isoformat() if start else None,ended_at=end.isoformat() if end else None,duration_seconds=round((effective_end-start).total_seconds(),6) if not issue else None,ongoing=ongoing,evidence_source='legacy_snapshot' if event['legacy'] else 'live',evidence_gap=issue or warning))
    records.sort(key=lambda row: (row['started_at'] or '',row['record_id'],row['segment_number']))

    def summarize(rows, start, end):
        intervals = {'system': [], 'human_wait': []}
        for row in rows:
            if row['duration_seconds'] is None or row['kind'] not in intervals:
                continue
            left = _date(row['started_at'])
            right = now if row['ongoing'] else _date(row['ended_at'])
            if start:
                left = max(left,start)
            if end:
                right = min(right,end)
            if right >= left:
                intervals[row['kind']].append((left,right))
        system = _seconds(intervals['system'])
        human = _seconds(intervals['human_wait'])
        combined = _seconds(intervals['system']+intervals['human_wait'])
        total = round((end-start).total_seconds(),6) if start and end and end >= start else None
        unknown_system = any(row['kind'] == 'system' for row in rows) and not any(row['kind'] == 'system' and row['duration_seconds'] is not None for row in rows)
        unknown_human = any(row['kind'] == 'human_wait' for row in rows) and not any(row['kind'] == 'human_wait' and row['duration_seconds'] is not None for row in rows)
        return dict(system_seconds=None if unknown_system else system,human_wait_seconds=None if unknown_human else human,overlap_seconds=round(system+human-combined,6),uncategorized_seconds=round(max(0,total-combined),6) if total is not None else None,total_seconds=total,recorded_execution_seconds=None if unknown_system else round(sum(row['duration_seconds'] or 0 for row in rows if row['kind']=='system'),6),historical_incomplete=bool(gaps))

    start = _date(task.get('created_at'))
    end = terminal_at if task['status'] in terminal_states else now
    if task.get('deleted_at'):
        end = _date(task['deleted_at'])
    totals = summarize(records,start,end)
    epochs = []
    for epoch in sorted({row['execution_epoch'] for row in records} | set(epoch_bounds)):
        rows = [row for row in records if row['execution_epoch']==epoch]
        starts = [_date(row['started_at']) for row in rows if _date(row['started_at'])]
        ends = [now if row['ongoing'] else _date(row['ended_at']) for row in rows]
        epoch_start = min(starts) if starts else None
        epoch_end = max(ends) if ends and all(ends) else None
        boundary_source = 'observed_envelope'
        if epoch in epoch_bounds and epoch_bounds[epoch]['start']:
            epoch_start = epoch_bounds[epoch]['start']
            epoch_end = epoch_bounds[epoch]['end'] or (now if epoch == task.get('execution_epoch') and task['status'] not in terminal_states else None)
            boundary_source = 'lifecycle'
        epochs.append(dict(execution_epoch=epoch,boundary_source=boundary_source,started_at=epoch_start.isoformat() if epoch_start else None,ended_at=epoch_end.isoformat() if epoch_end else None,**summarize(rows,epoch_start,epoch_end)))
    return dict(task_id=task['task_id'],as_of=now.isoformat(),started_at=start.isoformat() if start else None,ended_at=terminal_at.isoformat() if terminal_at else None,definitions={'system_seconds':'Known intervals only: union of recorded stage wall intervals, including model/tool waits; not CPU time. Missing intervals are excluded, not zero-duration executions.','human_wait_seconds':'Known intervals only: union of open-to-resolved/cancelled manual human gate intervals. Unknown boundaries are excluded.','total_seconds':'Task creation to recorded completion, or as_of while active.','epochs':'Lifecycle boundaries when journaled; otherwise observed interval envelope only (boundary_source identifies which).','uncategorized_seconds':'Lifecycle time outside known system and human intervals; not attributed to human waiting.','recorded_execution_seconds':'Sum of execution segments; parallel intervals can overlap.'},totals=totals,epochs=epochs,records=records,historical_incomplete=bool(gaps),evidence_gaps=sorted(gaps))


def timing_csv(report: dict[str, Any]) -> str:
    fields = ['row_type','task_id','as_of','execution_epoch','kind','record_id','stage_id','gate_id','attempt_number','segment_number','status','started_at','ended_at','duration_seconds','ongoing','evidence_source','evidence_gap','system_seconds','human_wait_seconds','overlap_seconds','uncategorized_seconds','total_seconds','recorded_execution_seconds','historical_incomplete','boundary_source']
    stream = io.StringIO(newline='')
    stream.write('\ufeff')
    writer = csv.DictWriter(stream,fieldnames=fields,extrasaction='ignore')
    writer.writeheader()
    def write(kind,row):
        values=dict(row_type=kind,task_id=report['task_id'],as_of=report['as_of'],**row)
        for key,value in values.items():
            if isinstance(value,str) and value.lstrip().startswith(('=','+','-','@','\t','\r','\n')):
                values[key]="'"+value
        writer.writerow(values)
    write('task_total',dict(report['totals'],started_at=report['started_at'],ended_at=report['ended_at'],evidence_gap='; '.join(report['evidence_gaps'])))
    for epoch in report['epochs']:
        write('epoch_total',epoch)
    for row in report['records']:
        write('record',row)
    return stream.getvalue()
