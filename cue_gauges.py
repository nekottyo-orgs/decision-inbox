"""Cue のタスク滞留 gauge 集計と OTel メトリクスへの記録。"""
import time

from cue_model import LANES
import cue_otel

CUE_GAUGE_REQUIRED_TABLES = ('tasks', 'check_tasks', 'check_runs')


def _cue_age_from_epoch(value, now_epoch):
    """Return whole seconds since a Unix epoch timestamp, or None when missing."""
    if value is None:
        return None
    return max(0, now_epoch - int(value))


def _collect_cue_check_bucket(connection, sql, check_names):
    """Run a per-check (check_name, count, oldest_epoch) query and zero-fill known checks."""
    counts = {check_name: 0 for check_name in check_names}
    oldest_epochs = {}
    for check_name, count, oldest in connection.execute(sql):
        counts[check_name] = int(count)
        oldest_epochs[check_name] = oldest
        check_names.add(check_name)
    for check_name in check_names:
        counts.setdefault(check_name, 0)
    return counts, oldest_epochs


def _collect_cue_task_gauges(connection, now_epoch):
    """Aggregate Cue task backlog gauges read-only, matching homelab cue_collector.py."""
    tasks = {
        (check_name, lane): int(count)
        for check_name, lane, count in connection.execute(
            """
            SELECT COALESCE(ct.check_name, 'none') AS check_name, t.lane, COUNT(*)
            FROM tasks AS t
            LEFT JOIN check_tasks AS ct ON ct.task_id = t.id
            GROUP BY COALESCE(ct.check_name, 'none'), t.lane
            """
        )
    }

    # Include every check known from check_tasks, check_runs, or tasks (including 'none')
    # so quiet checks emit 0 series instead of vanishing.
    check_names = {
        row[0] for row in connection.execute('SELECT DISTINCT check_name FROM check_tasks')
    }
    check_names.update(
        row[0] for row in connection.execute('SELECT DISTINCT check_name FROM check_runs')
    )
    check_names.update(check_name for check_name, _ in tasks)
    # Zero-fill missing (check, lane) pairs so Prometheus doesn't see stale lookback values via OTLP push.
    for check_name in check_names:
        for lane in LANES:
            tasks.setdefault((check_name, lane), 0)

    claimed, oldest_claim_epochs = _collect_cue_check_bucket(
        connection,
        """
        SELECT COALESCE(ct.check_name, 'none') AS check_name,
               COUNT(*),
               MIN(CASE WHEN t.claimed_at <> ''
                        THEN CAST(strftime('%s', t.claimed_at) AS INTEGER) END)
        FROM tasks AS t
        LEFT JOIN check_tasks AS ct ON ct.task_id = t.id
        WHERE t.lane = 'doing' AND t.claimed_by <> ''
        GROUP BY COALESCE(ct.check_name, 'none')
        """,
        check_names,
    )
    oldest_claim = {
        check_name: 0 if (age := _cue_age_from_epoch(oldest_claim_epochs.get(check_name), now_epoch)) is None else age
        for check_name in check_names
    }

    # Include every claimant ever seen in tasks (claimed_by <> '') so claimants whose
    # doing-count is 0 emit 0 instead of vanishing into Prometheus lookback staleness.
    # Moving a task out of doing clears claimed_by (cue_store.py), so a claimant with
    # non-doing rows still carrying claimed_by only exists in legacy DBs from before
    # that change; those are the rows this 0-count covers.
    claimed_by = {
        claimant: int(count)
        for claimant, count in connection.execute(
            """
            SELECT claimed_by, SUM(CASE WHEN lane = 'doing' THEN 1 ELSE 0 END)
            FROM tasks
            WHERE claimed_by <> ''
            GROUP BY claimed_by
            """
        )
    }

    unprocessed, oldest_unprocessed_epochs = _collect_cue_check_bucket(
        connection,
        """
        SELECT COALESCE(ct.check_name, 'none') AS check_name,
               COUNT(*),
               MIN(CAST(strftime('%s', t.updated_at) AS INTEGER))
        FROM tasks AS t
        LEFT JOIN check_tasks AS ct ON ct.task_id = t.id
        WHERE t.lane = 'todo' AND (t.result IS NULL OR t.result = '')
        GROUP BY COALESCE(ct.check_name, 'none')
        """,
        check_names,
    )
    oldest_unprocessed = {
        check_name: 0 if (age := _cue_age_from_epoch(oldest_unprocessed_epochs.get(check_name), now_epoch)) is None else age
        for check_name in check_names
    }

    todo, oldest_todo_epochs = _collect_cue_check_bucket(
        connection,
        """
        SELECT COALESCE(ct.check_name, 'none') AS check_name,
               COUNT(*),
               MIN(CAST(strftime('%s', t.created_at) AS INTEGER))
        FROM tasks AS t
        LEFT JOIN check_tasks AS ct ON ct.task_id = t.id
        WHERE t.lane = 'todo'
        GROUP BY COALESCE(ct.check_name, 'none')
        """,
        check_names,
    )
    valid_todo_epochs = [int(ep) for ep in oldest_todo_epochs.values() if ep is not None]
    oldest_todo_epoch = min(valid_todo_epochs) if valid_todo_epochs else None
    oldest_todo_age = _cue_age_from_epoch(oldest_todo_epoch, now_epoch)
    if oldest_todo_age is None:
        oldest_todo_age = 0

    unnotified = connection.execute(
        'SELECT COUNT(*) FROM check_tasks WHERE needs_wake = 1'
    ).fetchone()[0]

    last_run_age = {}
    for check_name, finished_epoch in connection.execute(
        """
        SELECT check_name, MAX(CAST(strftime('%s', finished_at) AS INTEGER))
        FROM check_runs
        GROUP BY check_name
        """
    ):
        age = _cue_age_from_epoch(finished_epoch, now_epoch)
        if age is not None:
            last_run_age[check_name] = age

    return {
        'tasks': tasks,
        'claimed': claimed,
        'claimed_by': claimed_by,
        'unprocessed': unprocessed,
        'todo': todo,
        'oldest_claim_age': oldest_claim,
        'oldest_unprocessed_age': oldest_unprocessed,
        'oldest_todo_age': oldest_todo_age,
        'check_tasks_unnotified': int(unnotified or 0),
        'check_last_run_age': last_run_age,
    }


def _record_cue_task_gauges(otel, db_path, *, readonly_db, table_exists, now_fn=time.time):
    """Read-only でタスク滞留 gauge を集計し、OTel バッチに積む (観測失敗で tick を止めず、不正な 0 も送らない)。"""
    if not otel.enabled:
        return
    try:
        now_epoch = int(now_fn())
        with readonly_db(db_path) as connection:
            if connection is None:
                return
            connection.execute('BEGIN')
            for table in CUE_GAUGE_REQUIRED_TABLES:
                if not table_exists(connection, table):
                    return
            metrics = _collect_cue_task_gauges(connection, now_epoch)
    except Exception as error:
        cue_otel._otel_warn(f'failed to collect Cue task gauges: {error!r}')
        return
    try:
        labeled_series = (
            ('cue_tasks', metrics['tasks'], ('check', 'lane')),
            ('cue_tasks_claimed', metrics['claimed'], ('check',)),
            ('cue_tasks_claimed_by', metrics['claimed_by'], ('claimed_by',)),
            ('cue_tasks_unprocessed', metrics['unprocessed'], ('check',)),
            ('cue_tasks_todo', metrics['todo'], ('check',)),
            ('cue_task_oldest_claim_age_seconds', metrics['oldest_claim_age'], ('check',)),
            ('cue_task_oldest_unprocessed_age_seconds', metrics['oldest_unprocessed_age'], ('check',)),
            ('cue_check_last_run_age_seconds', metrics['check_last_run_age'], ('check',)),
        )
        for name, mapping, label_names in labeled_series:
            for key, value in sorted(mapping.items()):
                label_values = key if isinstance(key, tuple) else (key,)
                otel.record_gauge(name, value, dict(zip(label_names, label_values)))
        otel.record_gauge('cue_task_oldest_todo_age_seconds', metrics['oldest_todo_age'])
        otel.record_gauge('cue_check_tasks_unnotified', metrics['check_tasks_unnotified'])
    except Exception as error:
        cue_otel._otel_warn(f'failed to record Cue task gauges: {error!r}')
