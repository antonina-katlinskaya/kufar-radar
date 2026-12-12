from rehearsal.stage29.trial_capacity import check
def test_trial_capacity():
    day="2026-12-12";u={"date":day,"read":3738210,"write":46394}
    good=check(480034816,u,day=day)
    assert good["estimated_remaining_bytes"]==10369184
    assert good["authorization_to_activate"] is False
    for size,usage,rows,nbytes in [(481000000,u,500,1500000),(480034816,{**u,"read":4500000},500,1500000),(480034816,{**u,"write":81000},500,1500000),(480034816,u,501,1500000),(480034816,u,500,1500001),(480034816,{**u,"date":"2026-12-11"},500,1500000)]:
        try:check(size,usage,rows,nbytes,day=day)
        except RuntimeError:continue
        raise AssertionError("Unsafe trial reserve accepted")
