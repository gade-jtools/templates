"""Work orders' manager reports: one function per report in the spec's `reports:`.

{work_order}, {site} and so on stand for the records the caller may read (kernel/reports.py).
"""


def overdue(report):
    """Open jobs past their due-by, longest overdue first."""
    return report.query("""
        SELECT w.id, w.number, w.title, w.status, w.priority, w.due_by, s.name AS site
        FROM {work_order} w JOIN {site} s ON s.id = w.site
        WHERE w.due_by < now() AND w.status NOT IN ('completed', 'closed', 'rejected')
        ORDER BY w.due_by""")


def cost_per_site(report):
    """Jobs and their cost (parts, time) at each site, costliest first."""
    rows = report.query("""
        SELECT s.name AS site, count(DISTINCT w.id) AS jobs,
          coalesce((SELECT sum(p.quantity * p.unit_cost) FROM {part_used} p JOIN {work_order} w2
            ON w2.id = p.work_order WHERE w2.site = s.id), 0)::bigint AS parts,
          coalesce((SELECT sum(extract(epoch FROM (t."end" - t.start)) / 3600 * t.rate)
            FROM {time_entry} t JOIN {work_order} w3 ON w3.id = t.work_order WHERE w3.site = s.id), 0)::bigint AS time
        FROM {site} s LEFT JOIN {work_order} w ON w.site = s.id
        GROUP BY s.id, s.name ORDER BY s.name""")
    for r in rows:
        r["total"] = r["parts"] + r["time"]
    return sorted(rows, key=lambda r: -r["total"])
