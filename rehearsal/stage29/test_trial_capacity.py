from rehearsal.stage29.trial_capacity import check
def test_trial_capacity():
    day="2026-12-12";u={"date":day,"read":3738210,"write":46394}
    good=check(480034816,u,day=day)
    assert good["estimated_remaining_bytes"]==12417184
    assert good["authorization_to_activate"] is False
    for size,usage,rows,nbytes in [(485452001,u,500,1500000),(480034816,{**u,"read":4500000},500,1500000),(480034816,{**u,"write":81000},500,1500000),(480034816,u,501,1500000),(480034816,u,500,1500001),(480034816,{**u,"date":"2026-12-11"},500,1500000)]:
        try:check(size,usage,rows,nbytes,day=day)
        except RuntimeError:continue
        raise AssertionError("Unsafe trial reserve accepted")

def test_known_pause_needs_exact_window_accounting():
    from rehearsal.stage29.trial_capacity import reconcile_pause
    stamps=[f"2026-12-14T{n}:00:00Z" for n in range(13,18)]
    data=[(456069,3083),(27280,1156),(124749,6911),(396212,4574)]
    rows=[dict(dimensions=dict(datetimeHour=h),sum=dict(rowsRead=r,rowsWritten=w))
          for h,(r,w) in zip(stamps[:1]+stamps[2:],data)]
    total=dict(rowsRead=1004310,rowsWritten=15724)
    report=dict(d1AnalyticsAdaptiveGroups=rows,pause=[],window=[dict(sum=total)])
    assert reconcile_pause(report,stamps)[1]["sum"]==dict(rowsRead=0,rowsWritten=0)
    for wrong in (dict(pause=[{}]),dict(window=[]),dict(window=[dict(sum=dict(total,rowsRead=1004311))]),
                  dict(window=[dict(sum=dict(total,rowsWritten=15723))]),dict(d1AnalyticsAdaptiveGroups=rows[::-1])):
        try:reconcile_pause({**report,**wrong},stamps)
        except RuntimeError:continue
        raise AssertionError("Unconfirmed pause accepted")
