"""원격 상태 DB 를 로컬에 **병합**한다 (git rebase 대신).

`botstate.sqlite3` 는 바이너리라 git 이 병합하지 못한다. 그래서 러너가
`git pull --rebase` 를 하면 반드시 충돌하고, 워크플로는 `rebase --abort`
후 push 실패를 echo 만 남긴다 — **그 회차에 수집·발행한 기록이 통째로
사라진다.** 로컬에서 사람이 푸시하는 동안에는 이게 매번 일어난다
(2026-10-05 실측: 봇의 마지막 상태 커밋 17:01, 이후 2시간 유실).

여기서는 git 에게 병합을 맡기지 않는다. 원격 DB 를 내려받아 **SQL 수준에서
행을 합친다.** 양쪽 모두의 수집·발행 기록이 남는다.

사용법:  python tools/merge_state.py          # origin/main 과 병합
"""
import os, subprocess, sqlite3, sys, tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DB = os.path.join(ROOT, "botstate.sqlite3")
TABLES = ("digest_log", "iv_page", "judgment", "published",
          "resolved_url", "seen", "seen_urls", "top10_draft",
          # setting 이 빠져 있어 draft_slot·draft_heal 마커가
          # 유실됐다(2026-10-05 감사).
          "setting")


def cols(c, t, db="main"):
    return [x[1] for x in c.execute(f"PRAGMA {db}.table_info({t})")]


def main():
    ref = sys.argv[1] if len(sys.argv) > 1 else "origin/main"
    try:
        blob = subprocess.run(["git", "show", f"{ref}:botstate.sqlite3"],
                              cwd=ROOT, capture_output=True, check=True).stdout
    except subprocess.CalledProcessError:
        print("[merge_state] 원격 DB 를 읽지 못했습니다 — 병합 생략")
        return
    if not blob:
        print("[merge_state] 원격 DB 가 비어 있습니다 — 병합 생략")
        return

    with tempfile.NamedTemporaryFile(suffix=".sqlite3", delete=False) as tmp:
        tmp.write(blob)
        remote = tmp.name

    c = sqlite3.connect(DB)
    try:
        c.execute("ATTACH ? AS r", (remote,))
    except sqlite3.Error as exc:
        print(f"[merge_state] 원격 DB 열기 실패 — {exc}")
        return

    added = 0
    for t in TABLES:
        shared = [x for x in cols(c, t) if x in cols(c, t, "r")]
        if not shared:
            continue
        before = c.execute(f"SELECT count(*) FROM main.{t}").fetchone()[0]
        cl = ",".join(f'"{x}"' for x in shared)
        c.execute(f"INSERT OR IGNORE INTO main.{t} ({cl}) SELECT {cl} FROM r.{t}")
        after = c.execute(f"SELECT count(*) FROM main.{t}").fetchone()[0]
        if after != before:
            print(f"[merge_state] {t}: +{after - before}")
            added += after - before

    # **top10_draft 는 더 나중에 만든 쪽이 이긴다.** INSERT OR IGNORE 는
    # 로컬이 이겨서, 상시 루프가 저장할 때 cstop10.yml(cron·수동)이 만든 새
    # 초안을 루프가 들고 있던 옛 초안으로 되돌렸다(2026-12-14 발견).
    # 그 초안의 게시 메시지 목록(setting draft_msgs:<날짜>)도 같이 따라간다 —
    # 안 그러면 새 초안 메시지가 06:50 에 지워지지 않고 남는다.
    newer = [x[0] for x in c.execute(
        "SELECT rd.publish_date FROM r.top10_draft rd"
        "  JOIN main.top10_draft md ON md.publish_date = rd.publish_date"
        " WHERE COALESCE(rd.built_at, 0) > COALESCE(md.built_at, 0)")]
    for pd in newer:
        c.execute("INSERT OR REPLACE INTO main.top10_draft"
                  " SELECT * FROM r.top10_draft WHERE publish_date = ?", (pd,))
        c.execute("INSERT OR REPLACE INTO main.setting (k, v)"
                  " SELECT k, v FROM r.setting WHERE k = ?",
                  (f"draft_msgs:{pd}",))
    if newer:
        print(f"[merge_state] top10_draft: 원격이 더 새 초안 {len(newer)}건 채택 "
              f"({', '.join(newer)})")

    # **초안 메시지 목록(draft_msgs:<날짜>)은 더 나중에 쓴 쪽이 이긴다.**
    # 초안 내용이 '유지'여도 다시 게시하면 목록만 바뀐다. 로컬 우선이면
    # 루프가 옛 목록으로 되돌려, 새로 올린 초안 메시지가 06:50 에 안 지워진다.
    # 기준: draft_msgs_ts:<날짜>. 양쪽 다 없으면(도입 전) 메시지 id 가 큰 쪽 —
    # 텔레그램 message_id 는 늘기만 한다.
    def _maxid(v):
        ids = [p.rsplit(":", 1)[-1] for p in (v or "").split(",") if ":" in p]
        return max([int(x) for x in ids if x.isdigit()] or [-1])
    switched = []
    for k, rv in c.execute("SELECT k, v FROM r.setting"
                           " WHERE k LIKE 'draft_msgs:%'").fetchall():
        pub = k.split(":", 1)[1]
        lv = (c.execute("SELECT v FROM main.setting WHERE k=?", (k,))
              .fetchone() or [None])[0]
        if lv == rv:
            continue
        def _ts(db):
            row = c.execute(f"SELECT v FROM {db}.setting WHERE k=?",
                            (f"draft_msgs_ts:{pub}",)).fetchone()
            try:
                return float(row[0]) if row else 0.0
            except (TypeError, ValueError):
                return 0.0
        rts, lts = _ts("r"), _ts("main")
        take = rts > lts if (rts or lts) else _maxid(rv) > _maxid(lv)
        if take:
            c.execute("INSERT OR REPLACE INTO main.setting (k, v) VALUES (?, ?)",
                      (k, rv))
            if rts:
                c.execute("INSERT OR REPLACE INTO main.setting (k, v)"
                          " VALUES (?, ?)", (f"draft_msgs_ts:{pub}", str(rts)))
            switched.append(pub)
    if switched:
        print(f"[merge_state] draft_msgs: 원격이 더 새 목록 채택 ({', '.join(switched)})")

    # published 의 빈 칸은 원격 값으로 채운다 (로컬에서 쓴 값은 보존)
    filled = 0
    for col in [x for x in cols(c, "published")
                if x in cols(c, "published", "r") and x != "key"]:
        filled += c.execute(
            f'UPDATE main.published SET "{col}" ='
            f' (SELECT r2."{col}" FROM r.published r2 WHERE r2.key = main.published.key)'
            f' WHERE "{col}" IS NULL AND EXISTS'
            f' (SELECT 1 FROM r.published r2 WHERE r2.key = main.published.key'
            f'  AND r2."{col}" IS NOT NULL)').rowcount
    c.commit()
    c.execute("DETACH r")
    os.unlink(remote)

    # 100MB 넘으면 GitHub 이 push 거부함 (2026-12-15~ 상태 저장 전부 실패, 104.9MB)
    # published 는 안 건드림. 판정/수집 흔적만 30일 지난 거 정리
    cut = __import__("time").time() - 30 * 86400
    gone = 0
    for sql in ("DELETE FROM judgment WHERE ts < ?",
                "DELETE FROM seen WHERE published_at < ?",
                "DELETE FROM seen_urls WHERE first_seen < ?",
                "DELETE FROM resolved_url WHERE ts < ?"):
        try:
            gone += c.execute(sql, (cut,)).rowcount
        except sqlite3.Error:
            pass
    c.commit()
    if gone:
        c.execute("VACUUM")
        print(f"[merge_state] 30일 지난 기록 {gone}건 정리, "
              f"{os.path.getsize(DB) / 1048576:.1f}MB")
    print(f"[merge_state] 병합 완료 — 행 {added}건 추가, 빈 칸 {filled}개 보충")


if __name__ == "__main__":
    main()
