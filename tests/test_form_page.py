"""test_form_page.py —— 单页表单的持久化、并发、幂等、迁移与转义用例。

运行：.venv/bin/python -m pytest tests/test_form_page.py -vv
这些用例同时是任务需求的可执行说明：每个测试对应叙述里的一个痛点。
"""
from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

import pytest
from starlette.testclient import TestClient

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import form_page as fp  # noqa: E402
from form_page import (  # noqa: E402
    FIELDS,
    FORM_ID,
    FormStore,
    RevisionConflict,
    esc,
    parse_legacy_text,
)


@pytest.fixture
def harness(tmp_path):
    app, rt, store = fp.create_app(tmp_path)
    with TestClient(app) as client:
        yield {"app": app, "client": client, "store": store, "dir": tmp_path}


def json_post(client, path, payload, **kwargs):
    return client.post(
        path, json=payload, headers={"Accept": "application/json"}, **kwargs
    )


def full_values(**overrides):
    values = {f.key: f.default for f in FIELDS}
    values.update(
        {
            "title": "3 楼会议室投影仪无法开机",
            "reporter": "王工",
            "contact": "13800001234",
            "location": "3 楼会议室",
            "category": "水电维修",
            "priority": "高",
            "detail": "开机后指示灯不亮，已换过插座",
        }
    )
    values.update(overrides)
    return values


# ---- 模板渲染与转义 ---------------------------------------------------------

def test_esc_helper_escapes_html_special_chars():
    assert esc("<a href='x'>&</a>") == "&lt;a href=&#x27;x&#x27;&gt;&amp;&lt;/a&gt;"
    assert esc(None) == ""


def test_page_renders_from_template_with_labels_and_defaults(harness):
    client = harness["client"]
    res = client.get("/")
    assert res.status_code == 200
    text = res.text
    for field in FIELDS:
        assert field.label in text
        assert f'name="{field.key}"' in text
    assert f'name="form_id" value="{FORM_ID}"' in text
    assert 'id="revision"' in text and 'id="idem_key"' in text
    # 模板默认值落到对应控件
    assert 'value="前台大厅"' in text
    assert '<option value="普通" selected>普通</option>' in text
    assert 'value="水电维修" selected' in text or (
        'value="水电维修"' in text and "selected" in text
    )
    # 页面自带的脚本与自动保存入口
    assert 'id="ticket-form"' in text
    assert "/draft" in text
    assert "提交单据" in text


def test_values_with_html_tags_are_escaped_not_rendered(harness):
    store = harness["store"]
    payload = {
        "title": '<script>alert("xss")</script>',
        "detail": "<b>加粗</b> 与 <img src=x onerror=alert(1)> 还有 & 符号",
        "reporter": '"><svg onload=alert(2)>',
    }
    store.save_draft(payload, expected_revision=0)
    text = harness["client"].get("/").text

    assert '&lt;script&gt;alert("xss")&lt;/script&gt;' in text
    assert '<script>alert("xss")</script>' not in text
    assert "&lt;b&gt;加粗&lt;/b&gt;" in text
    assert "&lt;img src=x onerror=alert(1)&gt;" in text
    assert "<img src=x onerror=alert(1)>" not in text
    assert '"><svg onload=alert(2)>' not in text
    assert "&amp; 符号" in text


def test_submissions_page_escapes_stored_values(harness):
    store = harness["store"]
    store.submit(
        full_values(title="<script>steal()</script>", detail="<i>x</i>"),
        idem_key="xss-order",
    )
    text = harness["client"].get("/submissions").text
    assert "&lt;script&gt;steal()&lt;/script&gt;" in text
    assert "<script>steal()</script>" not in text
    assert "&lt;i&gt;x&lt;/i&gt;" in text
    assert "TICKET-0001" in text


# ---- 刷新不丢、重启不丢、跨标签/worker 同一份 -------------------------------

def test_refresh_restores_autosaved_draft(harness):
    client = harness["client"]
    res = client.post(
        "/draft",
        data={"title": "填到一半的标题", "detail": "已经写了大半段", "revision": ""},
        headers={"Accept": "application/json"},
    )
    assert res.status_code == 200, res.text
    assert res.json()["revision"] == 1

    # 模拟刷新/新开标签：全新 TestClient，不带任何会话 cookie
    fresh = TestClient(harness["app"])
    page = fresh.get("/").text
    assert "填到一半的标题" in page
    assert "已经写了大半段" in page
    state = fresh.get("/api/state").json()
    assert state["revision"] == 1
    assert state["values"]["title"] == "填到一半的标题"


def test_data_survives_new_store_instance_like_service_restart(tmp_path):
    first = FormStore(tmp_path)
    first.save_draft(full_values(title="重启前写的内容"), expected_revision=0)

    # 新进程/新实例重新打开同一数据目录
    restarted = FormStore(tmp_path)
    doc, warnings = restarted.load()
    assert doc["revision"] == 1
    assert doc["values"]["title"] == "重启前写的内容"
    assert not any("损坏" in w for w in warnings)

    app, _rt, _store = fp.create_app(tmp_path)
    with TestClient(app) as client:
        state = client.get("/api/state").json()
        assert state["values"]["title"] == "重启前写的内容"
        assert "重启前写的内容" in client.get("/").text


def test_same_identifier_shared_by_two_tabs_and_two_apps(tmp_path):
    app_a, _rt_a, store_a = fp.create_app(tmp_path)
    app_b, _rt_b, store_b = fp.create_app(tmp_path)
    with TestClient(app_a) as tab_a, TestClient(app_b) as tab_b:
        r = json_post(tab_a, "/draft", {"title": "标签 A 填写", "revision": 0})
        assert r.status_code == 200

        # 另一个标签/另一个 worker 立刻读到同一份
        state_b = tab_b.get("/api/state").json()
        assert state_b["form_id"] == FORM_ID
        assert state_b["revision"] == 1
        assert state_b["values"]["title"] == "标签 A 填写"
        assert store_b.load()[0]["values"]["title"] == "标签 A 填写"

        # 标签 B 基于版本 1 保存成功
        r = json_post(tab_b, "/draft", {"title": "标签 B 续写", "revision": 1})
        assert r.status_code == 200 and r.json()["revision"] == 2

        # 标签 A 手里还是旧版本 1，晚到的保存必须被拒，不能盖掉 B
        stale = json_post(tab_a, "/draft", {"title": "标签 A 旧稿覆盖", "revision": 1})
        assert stale.status_code == 409
        body = stale.json()
        assert body["error"] == "revision_conflict"
        assert body["revision"] == 2

        final = tab_a.get("/api/state").json()
        assert final["values"]["title"] == "标签 B 续写"


# ---- 重复提交幂等 -----------------------------------------------------------

def test_duplicate_api_submission_with_same_key_creates_one_order(harness):
    client = harness["client"]
    payload = full_values(title="连点两下的同一张单")
    first = json_post(client, "/", {**payload, "idem_key": "double-click-key", "revision": 0})
    second = json_post(client, "/", {**payload, "idem_key": "double-click-key", "revision": 0})
    assert first.status_code == 200 and second.status_code == 200
    assert first.json()["order_id"] == "TICKET-0001"
    assert first.json()["duplicate"] is False
    assert second.json()["order_id"] == "TICKET-0001"
    assert second.json()["duplicate"] is True
    assert len(harness["store"].list_orders()) == 1


def test_duplicate_classic_form_post_redirects_to_same_order(harness):
    client = harness["client"]
    state = client.get("/api/state").json()
    form = {
        "title": "无 JS 表单连点",
        "idem_key": "classic-token-1",
        "revision": str(state["revision"]),
    }
    first = client.post("/", data=form, follow_redirects=False)
    assert first.status_code == 303
    assert first.headers["location"] == "/?done=TICKET-0001"

    second = client.post("/", data=form, follow_redirects=False)
    assert second.status_code == 303
    assert second.headers["location"] == "/?done=TICKET-0001"

    orders = harness["store"].list_orders()
    assert len(orders) == 1
    assert orders[0]["idem_key"] == "classic-token-1"

    done_page = client.get("/?done=TICKET-0001").text
    assert "提交成功，单号 TICKET-0001" in done_page


def test_concurrent_submissions_with_distinct_keys_all_persist(tmp_path):
    store = FormStore(tmp_path)
    import threading

    errors: list[Exception] = []

    def worker(index: int):
        try:
            store.submit(
                full_values(title=f"并发单 {index}"),
                idem_key=f"thread-key-{index}",
            )
        except Exception as exc:  # pragma: no cover - 失败时收集
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(20)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert errors == []
    orders = store.list_orders()
    assert len(orders) == 20
    assert len({o["order_id"] for o in orders}) == 20
    assert len({o["idem_key"] for o in orders}) == 20


# ---- 乐观版本：晚交不能盖早交 ----------------------------------------------

def test_stale_submit_is_rejected_and_creates_no_order(harness):
    store = harness["store"]
    store.save_draft({"title": "最新稿"}, expected_revision=0)  # rev 1
    store.save_draft({"title": "更新稿"}, expected_revision=1)   # rev 2

    with pytest.raises(RevisionConflict) as excinfo:
        store.submit(full_values(title="旧页面提交"), idem_key="stale-submit",
                     expected_revision=1)
    assert excinfo.value.current["revision"] == 2

    client = harness["client"]
    res = json_post(client, "/", {
        **full_values(title="HTTP 旧版提交"),
        "idem_key": "http-stale",
        "revision": 1,
    })
    assert res.status_code == 409
    assert res.json()["error"] == "revision_conflict"
    assert res.json()["revision"] == 2
    assert harness["store"].list_orders() == []

    # 带正确版本的提交成功
    ok = json_post(client, "/", {
        **full_values(title="新版提交"),
        "idem_key": "fresh-submit",
        "revision": 2,
    })
    assert ok.status_code == 200 and ok.json()["order_id"] == "TICKET-0001"


def test_classic_post_conflict_returns_409_page_with_latest_values(harness):
    store = harness["store"]
    store.save_draft({"title": "其它标签刚保存的新值"}, expected_revision=0)  # rev1
    client = harness["client"]
    res = client.post(
        "/",
        data={"title": "旧标签的旧值", "idem_key": "classic-stale", "revision": "0"},
        follow_redirects=False,
    )
    assert res.status_code == 409
    assert "版本冲突" in res.text
    assert "其它标签刚保存的新值" in res.text
    assert "旧标签的旧值" not in res.text


# ---- 崩溃恢复：没收尾的那份保留上一份 ---------------------------------------

def test_corrupt_current_file_falls_back_to_previous_backup(tmp_path):
    store = FormStore(tmp_path)
    store.save_draft({"title": "第一版完好"}, expected_revision=0)
    store.save_draft({"title": "第二版完好"}, expected_revision=1)
    assert (tmp_path / "form.json.bak").is_file()

    # 模拟旧程序写到一半机器黑了：form.json 是截断的坏 JSON
    (tmp_path / "form.json").write_bytes(
        '{"form_id":"repair-ticket-form","revision":2,'
        '"values":{"title":"第二版'.encode("utf-8")
    )

    recovered = FormStore(tmp_path)
    doc, warnings = recovered.load()
    assert doc["revision"] == 1
    assert doc["values"]["title"] == "第一版完好"
    assert any("备份" in warning for warning in warnings)
    assert (tmp_path / "quarantine").is_dir()
    assert list((tmp_path / "quarantine").glob("*.bad"))

    app, _rt, _store = fp.create_app(tmp_path)
    with TestClient(app) as client:
        page = client.get("/")
        assert page.status_code == 200
        assert "第一版完好" in page.text


def test_stray_temp_and_corrupt_backup_do_not_break_loading(tmp_path):
    store = FormStore(tmp_path)
    store.save_draft({"title": "正常版本"}, expected_revision=0)
    (tmp_path / "form.json.tmp.12345.deadbeef").write_text("{半截", encoding="utf-8")
    doc, warnings = FormStore(tmp_path).load()
    assert doc["values"]["title"] == "正常版本"
    assert warnings == []


# ---- 老的一行一项迁移 + 容错 ------------------------------------------------

def test_legacy_keyvalue_migrates_defaults_and_keeps_unreadable_lines(harness):
    legacy = harness["dir"] / "legacy.txt"
    legacy.write_text(
        "报修标题=老单子的标题\n"
        "填报人=张三\n"
        "地点=旧大厅\n"
        "故障类别=网络设备\n"
        "这一行没有分隔符，也对不上任何字段\n"
        "备注=当年随手记的一行\n",
        encoding="utf-8",
    )
    client = harness["client"]
    state = client.get("/api/state").json()
    assert state["revision"] == 1
    assert state["values"]["title"] == "老单子的标题"
    assert state["values"]["reporter"] == "张三"
    assert state["values"]["location"] == "旧大厅"
    assert state["values"]["category"] == "网络设备"
    # 没填的项取模板默认
    assert state["values"]["priority"] == "普通"
    assert state["values"]["contact"] == ""
    assert any("一行一项" in w for w in state["warnings"])
    # 读不通的行原样保留
    assert "这一行没有分隔符，也对不上任何字段" in state["extra_lines"]
    assert "备注=当年随手记的一行" in state["extra_lines"]

    page = client.get("/").text
    assert "老单子的标题" in page
    assert "这一行没有分隔符，也对不上任何字段" in page
    assert "备注=当年随手记的一行" in page
    assert "<option value=\"普通\" selected>普通</option>" in page


def test_legacy_positional_lines_map_to_template_order(tmp_path):
    legacy = tmp_path / "legacy.txt"
    legacy.write_text(
        "位置式标题\n李四\n13900000000\n旧楼栋\n办公家具\n低\n老式描述\n多出的一行\n",
        encoding="utf-8",
    )
    doc, _warnings = FormStore(tmp_path).load()
    assert doc["values"] == {
        "title": "位置式标题",
        "reporter": "李四",
        "contact": "13900000000",
        "location": "旧楼栋",
        "category": "办公家具",
        "priority": "低",
        "detail": "老式描述",
    }
    assert doc["legacy_extra_lines"] == ["多出的一行"]


def test_legacy_bad_encoding_and_bad_line_do_not_abort(tmp_path):
    legacy = tmp_path / "legacy.txt"
    legacy.write_bytes(
        b"\xff\xfe\x00garbage line\n" + "标题=仍然能读的标题\n".encode("utf-8")
    )
    text = fp.read_text_lenient(legacy)
    parsed, extra = parse_legacy_text(text)
    assert parsed.get("title") == "仍然能读的标题"
    assert extra  # 坏行被保留而不是抛异常

    doc, warnings = FormStore(tmp_path).load()
    assert doc["values"].get("title") == "仍然能读的标题"
    assert not any("Traceback" in w for w in warnings)


def test_parse_legacy_text_handles_empty_and_unknown():
    parsed, extra = parse_legacy_text("\n\n  \n")
    assert parsed == {} and extra == []
    parsed, extra = parse_legacy_text("标题=A\n未知字段=xyz\n\n描述=补一段\n")
    assert parsed == {"title": "A", "detail": "补一段"}
    assert extra == ["未知字段=xyz"]


# ---- 两个真实 worker 进程共享同一数据目录 -----------------------------------

def _free_port() -> int:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]
    finally:
        sock.close()


def _http_request(url: str, data: dict | None = None, timeout: float = 5.0):
    if data is None:
        req = urllib.request.Request(url)
    else:
        body = urllib.parse.urlencode(data).encode("utf-8")
        req = urllib.request.Request(url, data=body, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, resp.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode("utf-8", errors="replace")


def _wait_ready(port: int, deadline_s: float = 25.0) -> bool:
    deadline = time.time() + deadline_s
    while time.time() < deadline:
        try:
            status, _body = _http_request(
                f"http://127.0.0.1:{port}/healthz", timeout=2.0
            )
            if status == 200:
                return True
        except OSError:
            pass
        time.sleep(0.4)
    return False


def test_two_worker_processes_share_one_form_identifier(tmp_path):
    shared_dir = tmp_path / "shared-form-data"
    port_one = _free_port()
    port_two = _free_port()
    base_env = {**os.environ, "FORM_PAGE_DATA_DIR": str(shared_dir), "HOST": "127.0.0.1"}
    log_one = open(tmp_path / "worker-one.log", "wb")
    log_two = open(tmp_path / "worker-two.log", "wb")
    proc_one = subprocess.Popen(
        [sys.executable, str(ROOT / "form_page.py")],
        cwd=str(ROOT),
        env={**base_env, "PORT": str(port_one)},
        stdout=log_one,
        stderr=subprocess.STDOUT,
    )
    proc_two = subprocess.Popen(
        [sys.executable, str(ROOT / "form_page.py")],
        cwd=str(ROOT),
        env={**base_env, "PORT": str(port_two)},
        stdout=log_two,
        stderr=subprocess.STDOUT,
    )
    try:
        assert _wait_ready(port_one), "worker 1 未就绪，见 worker-one.log"
        assert _wait_ready(port_two), "worker 2 未就绪，见 worker-two.log"

        status, body = _http_request(
            f"http://127.0.0.1:{port_one}/draft",
            data={"title": "worker 一号写入", "revision": "0"},
        )
        assert status == 200, body
        assert json.loads(body)["revision"] == 1

        # 第二个 worker 立刻读到同一份
        status, body = _http_request(f"http://127.0.0.1:{port_two}/api/state")
        assert status == 200, body
        state = json.loads(body)
        assert state["revision"] == 1
        assert state["values"]["title"] == "worker 一号写入"

        # 第二个 worker 接着写新版本，第一个 worker 也能看到
        status, body = _http_request(
            f"http://127.0.0.1:{port_two}/draft",
            data={"title": "worker 二号续写", "revision": "1"},
        )
        assert status == 200, body
        assert json.loads(body)["revision"] == 2

        status, body = _http_request(f"http://127.0.0.1:{port_one}/api/state")
        assert status == 200
        assert json.loads(body)["values"]["title"] == "worker 二号续写"

        # 两个进程都能渲染同一张页
        assert _http_request(f"http://127.0.0.1:{port_two}/")[0] == 200
        assert _http_request(f"http://127.0.0.1:{port_one}/submissions")[0] == 200
    finally:
        for proc in (proc_one, proc_two):
            proc.terminate()
        for proc in (proc_one, proc_two):
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=10)
        log_one.close()
        log_two.close()


def test_healthz_reports_form_identifier(harness):
    res = harness["client"].get("/healthz")
    assert res.status_code == 200
    assert res.json() == {"ok": True, "form_id": FORM_ID}
