"""单页报修/登记表单：模板渲染、值转义、跨标签与跨 worker 共享存储。

这是任务 reczz28hhADpMyui 要求补上的“这张单页”。它用 FastHTML 写页面，
用数据目录里的普通文件做持久化，因此：

* 刷新页面或服务重启后，已自动保存的内容仍然在；
* 同一个 form_id 在多个浏览器标签、多个 worker 进程之间读的是同一份文件；
* 提交带幂等键，连点两次或重放只会落一单；
* 保存/提交带乐观版本号，旧版本的晚到写入会被拒绝，盖不掉新版本；
* 写入走“临时文件 + fsync + 原子替换 + 上一份备份”，写到一半掉电时
  读不通的新文件会被隔离，自动回退到上一份完好版本；
* 最早的“一行一项”老格式（legacy.txt）会被接上，缺的项取模板默认值，
  读不通的行原样保留为一行，不影响其它行；
* 所有用户值都经 FastHTML/fastcore 的 HTML 转义后再显示，带标签的值
  只会显示成文本，撑不乱布局。

运行：

    .venv/bin/python form_page.py

可用环境变量 FORM_PAGE_DATA_DIR 指定数据目录、HOST/PORT 指定监听。
测试见 tests/test_form_page.py。
"""
from __future__ import annotations

import fcntl
import html
import json
import os
import re
import shutil
import threading
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fastcore.xml import Safe
from fasthtml.common import (
    A,
    Button,
    Code,
    Div,
    Form,
    Input,
    Li,
    Label,
    Option,
    P,
    Script,
    Select,
    Span,
    Style,
    Table,
    Tbody,
    Textarea,
    Td,
    Th,
    Thead,
    Tr,
    Ul,
    Titled,
    FtResponse,
    fast_app,
)
from starlette.requests import Request
from starlette.responses import JSONResponse, RedirectResponse

FORM_ID = "repair-ticket-form"
"""这张单页的固定标识：所有标签、所有 worker 都认这一个标识。"""

TEMPLATE_VERSION = 1
MAX_VALUE_LEN = 20_000


def esc(value: Any) -> str:
    """把任意值转成可安全放进 HTML 文本/属性的字符串。"""
    return html.escape("" if value is None else str(value), quote=True)


@dataclass(frozen=True)
class Field:
    key: str
    label: str
    kind: str = "text"  # text | textarea | select
    default: str = ""
    options: tuple[str, ...] = ()
    placeholder: str = ""
    aliases: tuple[str, ...] = ()


#: 表单模板：字段顺序就是老版本“一行一项”的行顺序。
FIELDS: tuple[Field, ...] = (
    Field("title", "报修标题", placeholder="例如：三楼会议室投影仪无法开机",
          aliases=("标题", "报修标题", "工单标题")),
    Field("reporter", "填报人", placeholder="你的姓名",
          aliases=("填报人", "上报人", "姓名", "联系人")),
    Field("contact", "联系电话", placeholder="手机或分机号",
          aliases=("联系电话", "电话", "联系方式", "手机号")),
    Field("location", "报修地点", default="前台大厅",
          placeholder="楼栋/楼层/房间",
          aliases=("地点", "报修地点", "位置", "地址")),
    Field("category", "故障类别", kind="select", default="水电维修",
          options=("水电维修", "网络设备", "办公家具", "空调暖通", "其他"),
          aliases=("类别", "故障类别", "分类", "类型")),
    Field("priority", "紧急程度", kind="select", default="普通",
          options=("低", "普通", "高", "紧急"),
          aliases=("优先级", "紧急程度", "紧急级别", "紧急度")),
    Field("detail", "故障描述", kind="textarea",
          placeholder="什么时候开始、现象是什么、已经做过什么",
          aliases=("描述", "故障描述", "详细描述", "问题描述")),
)
FIELD_BY_KEY: dict[str, Field] = {f.key: f for f in FIELDS}
FIELD_KEYS: tuple[str, ...] = tuple(f.key for f in FIELDS)

_KEY_ALIASES: dict[str, str] = {}
for _f in FIELDS:
    _KEY_ALIASES[_f.key] = _f.key
    _KEY_ALIASES[_f.label] = _f.key
    for _alias in _f.aliases:
        _KEY_ALIASES[_alias] = _f.key


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def effective_values(values: dict[str, Any] | None) -> dict[str, str]:
    """按模板补齐默认值：数据里缺的项取字段默认，None 也回落到默认。"""
    values = values or {}
    out: dict[str, str] = {}
    for f in FIELDS:
        raw = values.get(f.key, f.default)
        out[f.key] = f.default if raw is None else str(raw)
    return out


_KV_LINE = re.compile(r"^\s*([^=:：]{1,60}?)\s*[=:：]\s*(.*?)\s*$")


def parse_legacy_text(text: str) -> tuple[dict[str, str], list[str]]:
    """解析最早的“一行一项”存档。

    支持两种老写法：

    * 键值行 ``字段=值`` / ``字段: 值``（键可以是字段 key 或中文标签/别名）；
    * 完全没有分隔符的纯值行，按模板字段顺序逐项对应。

    任何认不出来的行都原样放进 ``extra``（留一行），解析绝不抛异常，
    其它行照常返回。缺的字段不在这里补默认，由 effective_values 补。
    """
    stripped = [line.strip() for line in text.splitlines()]

    kv_hits = 0
    for line in stripped:
        if not line:
            continue
        match = _KV_LINE.match(line)
        if match and _KEY_ALIASES.get(match.group(1).strip()):
            kv_hits += 1

    parsed: dict[str, str] = {}
    extra: list[str] = []

    if kv_hits:
        for line in stripped:
            if not line:
                continue
            match = _KV_LINE.match(line)
            key = _KEY_ALIASES.get(match.group(1).strip()) if match else None
            if key:
                value = match.group(2).strip()
                if value:
                    parsed[key] = value
                continue
            extra.append(line)
        return parsed, extra

    positional = [line for line in stripped if line]
    for index, line in enumerate(positional):
        if index < len(FIELDS):
            parsed[FIELDS[index].key] = line
        else:
            extra.append(line)
    return parsed, extra


def read_text_lenient(path: Path) -> str:
    """读老文件：先 UTF-8（含 BOM），再试 GB18030，最后替换坏字节。"""
    data = Path(path).read_bytes()
    for encoding in ("utf-8-sig", "utf-8", "gb18030"):
        try:
            return data.decode(encoding)
        except UnicodeDecodeError:
            continue
    return data.decode("utf-8", errors="replace")


class RevisionConflict(Exception):
    """提交/保存携带的版本号落后于数据目录里的当前版本。"""

    def __init__(self, current: dict[str, Any], expected: int | None):
        self.current = current
        self.expected = expected
        super().__init__(
            f"revision conflict: expected {expected}, "
            f"current {current.get('revision')}"
        )


@dataclass
class SubmitOutcome:
    order: dict[str, Any]
    duplicate: bool
    document: dict[str, Any]
    warnings: list[str]


class FormStore:
    """文件支撑的单表存储；同一 data_dir 的多个实例/进程共享同一份数据。"""

    def __init__(self, data_dir: str | Path, form_id: str = FORM_ID,
                 legacy_name: str = "legacy.txt"):
        self.data_dir = Path(data_dir)
        self.form_id = form_id
        self.legacy_path = self.data_dir / legacy_name
        self._thread_lock = threading.RLock()

    @property
    def doc_path(self) -> Path:
        return self.data_dir / "form.json"

    @property
    def backup_path(self) -> Path:
        return self.data_dir / "form.json.bak"

    @property
    def orders_path(self) -> Path:
        return self.data_dir / "submissions.json"

    @property
    def orders_backup_path(self) -> Path:
        return self.data_dir / "submissions.json.bak"

    @property
    def lock_path(self) -> Path:
        return self.data_dir / "store.lock"

    @property
    def quarantine_dir(self) -> Path:
        return self.data_dir / "quarantine"

    @contextmanager
    def _transaction(self):
        # 进程内多线程互斥 + 跨进程 flock；两个 worker 进程也串行化写序列。
        self.data_dir.mkdir(parents=True, exist_ok=True)
        with self._thread_lock:
            lock_fh = open(self.lock_path, "a+", encoding="utf-8")
            try:
                fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX)
                yield
            finally:
                try:
                    fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)
                finally:
                    lock_fh.close()

    def _atomic_write(self, path: Path, payload: str | bytes) -> None:
        """同目录临时文件 + fsync + 原子替换，掉电也不会留下半截目标文件。"""
        path.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(payload, str):
            payload = payload.encode("utf-8")
        tmp = path.with_name(
            f"{path.name}.tmp.{os.getpid()}.{uuid.uuid4().hex[:8]}"
        )
        with open(tmp, "wb") as fh:
            fh.write(payload)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
        try:
            dir_fd = os.open(path.parent, os.O_RDONLY)
            try:
                os.fsync(dir_fd)
            finally:
                os.close(dir_fd)
        except OSError:
            pass

    @staticmethod
    def _read_json(path: Path) -> Any:
        with open(path, "rb") as fh:
            return json.loads(fh.read().decode("utf-8"))

    @staticmethod
    def _valid_doc(doc: Any) -> bool:
        return (
            isinstance(doc, dict)
            and isinstance(doc.get("revision"), int)
            and isinstance(doc.get("values"), dict)
        )

    def _quarantine(self, path: Path, tag: str) -> str:
        self.quarantine_dir.mkdir(parents=True, exist_ok=True)
        dest = self.quarantine_dir / f"{path.name}.{tag}.{uuid.uuid4().hex[:8]}.bad"
        try:
            shutil.move(str(path), str(dest))
        except OSError:
            try:
                dest.write_bytes(path.read_bytes())
                path.unlink()
            except OSError:
                pass
        return str(dest)

    def _fresh_doc(self) -> dict[str, Any]:
        now = _now_iso()
        return {
            "form_id": self.form_id,
            "template_version": TEMPLATE_VERSION,
            "revision": 0,
            "values": {},
            "created_at": now,
            "updated_at": now,
        }

    def _migrate_legacy(self, warnings: list[str]) -> dict[str, Any] | None:
        if not self.legacy_path.is_file():
            return None
        try:
            text = read_text_lenient(self.legacy_path)
            parsed, extra = parse_legacy_text(text)
        except OSError as exc:
            warnings.append(f"老格式文件 {self.legacy_path.name} 读不出来：{exc}")
            return None
        doc = self._fresh_doc()
        doc["revision"] = 1
        doc["values"] = parsed
        doc["migrated_from"] = self.legacy_path.name
        doc["legacy_extra_lines"] = extra
        warnings.append(
            f"已接上老的一行一项存档 {self.legacy_path.name}："
            f"识别 {len(parsed)} 项，默认补齐其余项"
        )
        if extra:
            warnings.append(f"{len(extra)} 行读不通，已原样保留为单独行")
        return doc

    def _recover_doc_locked(self, warnings: list[str]) -> dict[str, Any]:
        # 1) 当前文件完好；文件不存在是全新目录，不算损坏
        try:
            doc = self._read_json(self.doc_path)
            if self._valid_doc(doc):
                return doc
            raise ValueError("文档结构不完整")
        except FileNotFoundError:
            pass
        except (OSError, ValueError, json.JSONDecodeError):
            if self.doc_path.exists():
                self._quarantine(self.doc_path, "corrupt-current")
            warnings.append("当前表单文件没收尾（损坏或截断），已隔离")

        # 2) 上一份完好备份：黑掉时保留的就是这一份
        try:
            bak = self._read_json(self.backup_path)
            if self._valid_doc(bak):
                warnings.append("已回退到上一份完好的备份 form.json.bak")
                self._atomic_write(self.doc_path, json.dumps(
                    bak, ensure_ascii=False, indent=2).encode("utf-8"))
                return bak
            if self.backup_path.exists():
                self._quarantine(self.backup_path, "corrupt-backup")
        except (OSError, ValueError, json.JSONDecodeError):
            if self.backup_path.exists():
                self._quarantine(self.backup_path, "corrupt-backup")

        # 3) 原子写残留的完整临时文件（崩溃发生在 replace 之前的极小窗口）
        temps = sorted(
            self.data_dir.glob("form.json.tmp.*"),
            key=lambda p: p.stat().st_mtime if p.exists() else 0,
            reverse=True,
        )
        for tmp in temps:
            try:
                cand = self._read_json(tmp)
                if self._valid_doc(cand):
                    warnings.append("已从写入临时文件恢复未完成的那份")
                    self._atomic_write(self.doc_path, json.dumps(
                        cand, ensure_ascii=False, indent=2).encode("utf-8"))
                    return cand
            except (OSError, ValueError, json.JSONDecodeError):
                continue

        # 4) 老的一行一项
        legacy = self._migrate_legacy(warnings)
        if legacy is not None:
            self._atomic_write(self.doc_path, json.dumps(
                legacy, ensure_ascii=False, indent=2).encode("utf-8"))
            return legacy

        # 5) 全新空白模板
        return self._fresh_doc()

    def load(self) -> tuple[dict[str, Any], list[str]]:
        with self._transaction():
            warnings: list[str] = []
            doc = self._recover_doc_locked(warnings)
            doc.setdefault("form_id", self.form_id)
            doc.setdefault("values", {})
            return doc, warnings

    @staticmethod
    def _merge_values(current: dict[str, Any], incoming: dict[str, Any]) -> dict[str, str]:
        merged = dict(current or {})
        for f in FIELDS:
            if f.key in incoming and incoming[f.key] is not None:
                merged[f.key] = str(incoming[f.key])[:MAX_VALUE_LEN]
        return {f.key: merged.get(f.key, f.default) for f in FIELDS}

    def _write_doc_atomic(self, doc: dict[str, Any]) -> None:
        # 先把当前完好文件留成上一份备份，再替换当前文件。
        if self.doc_path.is_file():
            try:
                self._atomic_write(self.backup_path, self.doc_path.read_bytes())
            except OSError:
                pass
        self._atomic_write(
            self.doc_path, json.dumps(doc, ensure_ascii=False, indent=2)
        )

    def save_draft(self, incoming: dict[str, Any],
                   expected_revision: int | None = None) -> tuple[dict[str, Any], list[str]]:
        """保存半成品草稿；版本不匹配时抛 RevisionConflict，绝不覆盖新版本。"""
        with self._transaction():
            warnings: list[str] = []
            doc = self._recover_doc_locked(warnings)
            current_rev = int(doc.get("revision", 0))
            if expected_revision is not None and expected_revision != current_rev:
                raise RevisionConflict(doc, expected_revision)
            doc["form_id"] = self.form_id
            doc["values"] = self._merge_values(doc.get("values", {}), incoming)
            doc["revision"] = current_rev + 1
            doc["updated_at"] = _now_iso()
            # legacy_extra_lines 是“读不通但保留下来的行”，后续保存不能丢掉
            self._write_doc_atomic(doc)
            return doc, warnings

    def _load_orders_locked(self) -> list[dict[str, Any]]:
        try:
            data = self._read_json(self.orders_path)
            orders = data.get("orders", []) if isinstance(data, dict) else data
            if isinstance(orders, list):
                return [o for o in orders if isinstance(o, dict)]
            raise ValueError("submissions.json 结构不完整")
        except (OSError, ValueError, json.JSONDecodeError):
            if self.orders_path.exists():
                self._quarantine(self.orders_path, "corrupt-orders")
            try:
                data = self._read_json(self.orders_backup_path)
                orders = data.get("orders", []) if isinstance(data, dict) else data
                if isinstance(orders, list):
                    return [o for o in orders if isinstance(o, dict)]
            except (OSError, ValueError, json.JSONDecodeError):
                pass
            return []

    def list_orders(self) -> list[dict[str, Any]]:
        with self._transaction():
            return self._load_orders_locked()

    def submit(self, incoming: dict[str, Any], idem_key: str,
               expected_revision: int | None = None) -> SubmitOutcome:
        idem_key = str(idem_key or "").strip() or uuid.uuid4().hex
        with self._transaction():
            warnings: list[str] = []
            doc = self._recover_doc_locked(warnings)
            orders = self._load_orders_locked()

            # 幂等：同一个标识的重复提交直接返回第一单，不再落第二单。
            for order in orders:
                if order.get("idem_key") == idem_key:
                    return SubmitOutcome(order=order, duplicate=True,
                                         document=doc, warnings=warnings)

            current_rev = int(doc.get("revision", 0))
            if expected_revision is not None and expected_revision != current_rev:
                raise RevisionConflict(doc, expected_revision)

            values = self._merge_values(doc.get("values", {}), incoming)
            new_revision = current_rev + 1
            max_no = 0
            for order in orders:
                match = re.match(r"TICKET-(\d+)$", str(order.get("order_id", "")))
                if match:
                    max_no = max(max_no, int(match.group(1)))
            order = {
                "order_id": f"TICKET-{max_no + 1:04d}",
                "idem_key": idem_key,
                "form_id": self.form_id,
                "revision": new_revision,
                "values": values,
                "created_at": _now_iso(),
            }
            orders.append(order)
            if self.orders_path.is_file():
                try:
                    self._atomic_write(self.orders_backup_path,
                                       self.orders_path.read_bytes())
                except OSError:
                    pass
            self._atomic_write(
                self.orders_path,
                json.dumps({"form_id": self.form_id, "orders": orders},
                           ensure_ascii=False, indent=2),
            )

            doc["form_id"] = self.form_id
            doc["values"] = values
            doc["revision"] = new_revision
            doc["updated_at"] = _now_iso()
            self._write_doc_atomic(doc)
            return SubmitOutcome(order=order, duplicate=False,
                                 document=doc, warnings=warnings)


# ---- 页面渲染（按模板 + 转义） ---------------------------------------------

PAGE_CSS = """
:root { color-scheme: light; }
body { margin: 0; background: #f4f6f8; font-family: -apple-system, "Segoe UI", "PingFang SC", "Microsoft YaHei", sans-serif; color: #1f2933; }
main.container { max-width: 860px; margin: 0 auto; padding: 28px 20px 64px; }
h1 { font-size: 26px; margin: 8px 0 4px; }
.sub { color: #64748b; margin: 0 0 20px; font-size: 14px; }
.card { background: #fff; border: 1px solid #e2e8f0; border-radius: 12px; padding: 22px 24px; box-shadow: 0 1px 2px rgba(15,23,42,.05); }
.field { margin-bottom: 16px; }
.field label { display: block; font-weight: 600; font-size: 14px; margin-bottom: 6px; }
.field input, .field select, .field textarea { width: 100%; box-sizing: border-box; padding: 9px 11px; border: 1px solid #cbd5e1; border-radius: 8px; font-size: 15px; font-family: inherit; background: #fff; color: #1f2933; }
.field textarea { min-height: 96px; resize: vertical; }
.field input:focus, .field select:focus, .field textarea:focus { outline: 2px solid #93c5fd; border-color: #3b82f6; }
.row2 { display: grid; grid-template-columns: 1fr 1fr; gap: 0 16px; }
@media (max-width: 640px) { .row2 { grid-template-columns: 1fr; } }
.actions { display: flex; align-items: center; gap: 14px; margin-top: 8px; }
button.primary { background: #2563eb; color: #fff; border: 0; border-radius: 8px; padding: 11px 26px; font-size: 16px; font-weight: 600; cursor: pointer; }
button.primary:disabled { background: #93a7c4; cursor: wait; }
.status { font-size: 14px; min-height: 20px; }
.status.ok { color: #15803d; }
.status.err { color: #b91c1c; }
.notice { border-radius: 8px; padding: 10px 14px; font-size: 14px; margin-bottom: 12px; border: 1px solid; }
.notice.ok { background: #f0fdf4; border-color: #bbf7d0; color: #166534; }
.notice.warn { background: #fffbeb; border-color: #fde68a; color: #92400e; }
.notice.err { background: #fef2f2; border-color: #fecaca; color: #991b1b; }
.meta { margin-top: 18px; font-size: 13px; color: #64748b; display: flex; gap: 14px; flex-wrap: wrap; align-items: center; }
a { color: #2563eb; }
table.orders { width: 100%; border-collapse: collapse; background: #fff; border-radius: 10px; overflow: hidden; }
table.orders th, table.orders td { border: 1px solid #e2e8f0; padding: 8px 10px; text-align: left; font-size: 13px; vertical-align: top; word-break: break-word; overflow-wrap: anywhere; }
table.orders th { background: #f1f5f9; }
.tagline { font-size: 13px; color: #64748b; }
.extra-lines { margin: 0; padding-left: 22px; }
.extra-lines li { font-size: 13px; color: #92400e; word-break: break-word; overflow-wrap: anywhere; margin-bottom: 4px; }
"""

PAGE_JS = r"""
(function () {
  var form = document.getElementById('ticket-form');
  if (!form) return;
  var statusEl = document.getElementById('form-status');
  var btn = document.getElementById('submit-btn');
  var revEl = document.getElementById('revision');
  var tokenEl = document.getElementById('idem_key');
  var timer = null;

  function setStatus(text, kind) {
    statusEl.textContent = text || '';
    statusEl.className = 'status' + (kind ? ' ' + kind : '');
  }

  function showConflict(info) {
    var banner = document.getElementById('conflict-banner');
    if (banner) {
      banner.hidden = false;
      var rev = info && typeof info.revision === 'number' ? info.revision : 'latest';
      banner.textContent = '另一个标签或 worker 已经保存了新版本（当前版本 ' + rev +
        '），本页的旧内容不能覆盖它。请重新载入页面后再填写。';
    }
    setStatus('版本冲突：旧页面的保存已被拒绝', 'err');
  }

  function postDraft() {
    var data = new FormData(form);
    fetch('/draft', { method: 'POST', body: data, headers: { 'Accept': 'application/json' } })
      .then(function (r) { return r.json().then(function (j) { return { ok: r.ok, json: j }; }); })
      .then(function (res) {
        if (res.ok && res.json && typeof res.json.revision === 'number') {
          revEl.value = String(res.json.revision);
          setStatus('草稿已自动保存 ' + new Date().toLocaleTimeString(), 'ok');
        } else if (res.json && res.json.error === 'revision_conflict') {
          showConflict(res.json);
        } else {
          setStatus('自动保存失败，内容仍在本页，请稍后再试', 'err');
        }
      })
      .catch(function () { setStatus('网络异常，草稿暂未保存', 'err'); });
  }

  function scheduleDraft() {
    if (timer) clearTimeout(timer);
    timer = setTimeout(postDraft, 400);
  }

  form.addEventListener('input', scheduleDraft);
  form.addEventListener('change', postDraft);
  window.addEventListener('pagehide', function () {
    try { navigator.sendBeacon('/draft', new FormData(form)); } catch (e) {}
  });

  form.addEventListener('submit', function (ev) {
    ev.preventDefault();
    if (btn.disabled) return;
    btn.disabled = true;
    var oldLabel = btn.textContent;
    btn.textContent = '提交中…';
    setStatus('正在提交…', '');
    fetch('/', { method: 'POST', body: new FormData(form), headers: { 'Accept': 'application/json' } })
      .then(function (r) { return r.json().then(function (j) { return { ok: r.ok, status: r.status, json: j }; }); })
      .then(function (res) {
        btn.disabled = false;
        btn.textContent = oldLabel;
        var j = res.json || {};
        if (res.status === 409 || j.error === 'revision_conflict') {
          showConflict(j);
          return;
        }
        if (!res.ok) { setStatus('提交失败，请重试（同一提交标识不会重复建单）', 'err'); return; }
        if (j.duplicate) {
          setStatus('这一单已经交过了，单号 ' + j.order_id + '，没有重复落单', 'ok');
        } else {
          setStatus('提交成功，单号 ' + j.order_id, 'ok');
        }
        if (j.next_idem_key) tokenEl.value = j.next_idem_key;
        if (typeof j.revision === 'number') revEl.value = String(j.revision);
      })
      .catch(function () {
        btn.disabled = false;
        btn.textContent = oldLabel;
        setStatus('网络异常：请重试；同一提交标识不会重复建单', 'err');
      });
  });
})();
"""


def _field_control(field: Field, value: str) -> Any:
    attrs: dict[str, Any] = {"id": field.key, "name": field.key}
    if field.kind == "textarea":
        return Textarea(value, rows="4", placeholder=field.placeholder, **attrs)
    if field.kind == "select":
        options = list(field.options)
        if value and value not in options:
            options = [value, *options]
        opts = [Option(opt, value=opt, selected=(opt == value)) for opt in options]
        return Select(*opts, **attrs)
    return Input(type="text", value=value, placeholder=field.placeholder,
                 maxlength=str(MAX_VALUE_LEN), **attrs)


def render_form_page(*, values: dict[str, str], revision: int, idem_key: str,
                     warnings: list[str] | None = None, done: str | None = None,
                     conflict: bool = False,
                     extra_lines: list[str] | None = None) -> Any:
    """按模板渲染单页；所有动态值都走 FastHTML 的自动转义。"""
    vals = effective_values(values)
    notices: list[Any] = []
    if done:
        notices.append(Div(f"提交成功，单号 {done}。可在“已交单据”里查看。",
                           cls="notice ok", role="status"))
    if conflict:
        notices.append(Div(
            "版本冲突：本页基于旧版本，晚到的保存不能盖掉新版本；"
            "已显示数据目录里的最新内容，请核对后重新提交。",
            id="conflict-banner", cls="notice err", role="alert"))
    for warning in warnings or []:
        notices.append(Div(warning, cls="notice warn"))

    full_blocks = [
        Div(Label(FIELDS[0].label, **{"for": "title"}),
            _field_control(FIELDS[0], vals["title"]), cls="field"),
        Div(Label(FIELDS[1].label, **{"for": "reporter"}),
            _field_control(FIELDS[1], vals["reporter"]), cls="field"),
        Div(
            Div(Label(FIELDS[2].label, **{"for": "contact"}),
                _field_control(FIELDS[2], vals["contact"]), cls="field"),
            Div(Label(FIELDS[3].label, **{"for": "location"}),
                _field_control(FIELDS[3], vals["location"]), cls="field"),
            cls="row2",
        ),
        Div(
            Div(Label(FIELDS[4].label, **{"for": "category"}),
                _field_control(FIELDS[4], vals["category"]), cls="field"),
            Div(Label(FIELDS[5].label, **{"for": "priority"}),
                _field_control(FIELDS[5], vals["priority"]), cls="field"),
            cls="row2",
        ),
        Div(Label(FIELDS[6].label, **{"for": "detail"}),
            _field_control(FIELDS[6], vals["detail"]), cls="field"),
    ]

    form = Form(
        Input(type="hidden", name="form_id", value=FORM_ID),
        Input(type="hidden", name="revision", id="revision", value=str(revision)),
        Input(type="hidden", name="idem_key", id="idem_key", value=idem_key),
        *notices,
        *full_blocks,
        Div(
            Button("提交单据", type="submit", id="submit-btn", cls="primary"),
            Div(id="form-status", cls="status", role="status", **{"aria-live": "polite"}),
            cls="actions",
        ),
        id="ticket-form",
        method="post",
        action="/",
        autocomplete="off",
    )

    extra_block = None
    if extra_lines:
        extra_block = Div(
            P("以下老格式行读不通，已原样保留为单独一行，不影响其它项：",
              cls="sub"),
            Ul(*[Li(line) for line in extra_lines], cls="extra-lines"),
            cls="card",
        )

    body = Div(
        P("同一标识在多个标签、多个 worker 之间共享；填写内容自动保存，"
          "重复点击不会产生第二单。", cls="sub"),
        Div(form, cls="card"),
        extra_block,
        Div(
            P("表单标识：", Code(FORM_ID),
              "　当前版本：", Span(str(revision), id="revision-label"),
              cls="tagline"),
            A("查看已交单据", href="/submissions"),
            cls="meta",
        ),
        Script(Safe(PAGE_JS)),
        cls="page-wrap",
    )
    return Titled("设备报修单 · 单页表单", Style(Safe(PAGE_CSS)), body)


def render_orders_page(orders: list[dict[str, Any]]) -> Any:
    head = Thead(Tr(
        Th("单号"), Th("提交时间"), Th("标题"), Th("填报人"), Th("地点"),
        Th("类别"), Th("优先级"), Th("描述"),
    ))
    if orders:
        body_rows = []
        for order in reversed(orders):
            values = effective_values(order.get("values", {}))
            body_rows.append(Tr(
                Td(order.get("order_id", "")),
                Td(order.get("created_at", "")),
                Td(values["title"]),
                Td(values["reporter"]),
                Td(values["location"]),
                Td(values["category"]),
                Td(values["priority"]),
                Td(values["detail"]),
            ))
        table = Table(head, Tbody(*body_rows), cls="orders")
    else:
        table = P("还没有已提交的单据。", cls="sub")
    body = Div(
        P("所有展示值都经过 HTML 转义，带标签的内容只按文本显示。", cls="sub"),
        Div(table, cls="card"),
        Div(A("返回填单页", href="/"), cls="meta"),
        cls="page-wrap",
    )
    return Titled("已交单据 · 设备报修单", Style(Safe(PAGE_CSS)), body)


# ---- HTTP 应用 -------------------------------------------------------------

DEFAULT_DATA_DIR = Path(
    os.environ.get("FORM_PAGE_DATA_DIR", Path(__file__).resolve().parent / "form_data")
)


def _wants_json(request: Request) -> bool:
    accept = request.headers.get("accept", "")
    return "application/json" in accept or request.headers.get("x-requested-with") == "fetch"


async def _payload(request: Request) -> dict[str, Any]:
    ctype = request.headers.get("content-type", "")
    if "application/json" in ctype:
        try:
            data = await request.json()
        except Exception:
            return {}
        return data if isinstance(data, dict) else {}
    form = await request.form()
    return {key: form.get(key) for key in form.keys()}


def _revision_from(payload: dict[str, Any]) -> int | None:
    raw = payload.get("revision")
    if raw is None or str(raw).strip() == "":
        return None
    return int(str(raw).strip())


def create_app(data_dir: str | Path | None = None, form_id: str = FORM_ID):
    """构造一个绑定到指定数据目录的应用（测试与多 worker 演示用）。"""
    store = FormStore(data_dir if data_dir is not None else DEFAULT_DATA_DIR,
                      form_id=form_id)
    app, rt = fast_app(pico=False, htmx=False, surreal=False)

    @rt("/healthz", methods=["GET"])
    def healthz() -> JSONResponse:
        return JSONResponse({"ok": True, "form_id": store.form_id})

    @rt("/api/state", methods=["GET"])
    def api_state() -> JSONResponse:
        doc, warnings = store.load()
        return JSONResponse({
            "form_id": doc.get("form_id", store.form_id),
            "revision": doc.get("revision", 0),
            "values": effective_values(doc.get("values", {})),
            "fields": [
                {"key": f.key, "label": f.label, "kind": f.kind,
                 "default": f.default, "options": list(f.options),
                 "placeholder": f.placeholder}
                for f in FIELDS
            ],
            "extra_lines": doc.get("legacy_extra_lines", []),
            "warnings": warnings,
        })

    @rt("/api/submissions", methods=["GET"])
    def api_submissions() -> JSONResponse:
        return JSONResponse({"orders": store.list_orders()})

    @rt("/", methods=["GET"])
    def page_get(request: Request):
        doc, warnings = store.load()
        done = request.query_params.get("done")
        idem_key = uuid.uuid4().hex
        return render_form_page(
            values=doc.get("values", {}),
            revision=int(doc.get("revision", 0)),
            idem_key=idem_key,
            warnings=warnings,
            done=done,
            extra_lines=doc.get("legacy_extra_lines", []),
        )

    @rt("/draft", methods=["POST"])
    async def draft_post(request: Request):
        payload = await _payload(request)
        try:
            expected = _revision_from(payload)
        except (TypeError, ValueError):
            return JSONResponse({"error": "bad_revision"}, status_code=400)
        try:
            doc, warnings = store.save_draft(payload, expected)
        except RevisionConflict as exc:
            return JSONResponse({
                "error": "revision_conflict",
                "revision": exc.current.get("revision"),
                "values": effective_values(exc.current.get("values", {})),
            }, status_code=409)
        return JSONResponse({
            "ok": True,
            "form_id": store.form_id,
            "revision": doc["revision"],
            "warnings": warnings,
        })

    @rt("/", methods=["POST"])
    async def page_post(request: Request):
        payload = await _payload(request)
        wants_json = _wants_json(request)
        idem_key = str(payload.get("idem_key") or "").strip()
        try:
            expected = _revision_from(payload)
        except (TypeError, ValueError):
            expected = None
        try:
            outcome = store.submit(payload, idem_key, expected)
        except RevisionConflict as exc:
            if wants_json:
                return JSONResponse({
                    "error": "revision_conflict",
                    "revision": exc.current.get("revision"),
                    "values": effective_values(exc.current.get("values", {})),
                }, status_code=409)
            return FtResponse(render_form_page(
                values=exc.current.get("values", {}),
                revision=int(exc.current.get("revision", 0)),
                idem_key=uuid.uuid4().hex,
                conflict=True,
                extra_lines=exc.current.get("legacy_extra_lines", []),
            ), status_code=409)

        if wants_json:
            return JSONResponse({
                "ok": True,
                "duplicate": outcome.duplicate,
                "order_id": outcome.order["order_id"],
                "revision": outcome.document.get("revision"),
                "order": outcome.order,
                "next_idem_key": uuid.uuid4().hex,
                "warnings": outcome.warnings,
            })
        return RedirectResponse(
            f"/?done={outcome.order['order_id']}", status_code=303
        )

    @rt("/submissions", methods=["GET"])
    def submissions_get():
        return render_orders_page(store.list_orders())

    return app, rt, store


app, rt, store = create_app()


def main() -> None:
    import uvicorn

    host = os.environ.get("HOST", "127.0.0.1")
    port = int(os.environ.get("PORT", "8000"))
    uvicorn.run(app, host=host, port=port, reload=False)


if __name__ == "__main__":
    main()
