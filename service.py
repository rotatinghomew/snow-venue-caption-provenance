"""本地节目文字服务。

把竞赛办公室、语言台、场馆屏幕与无障碍终端四个渠道的来件整理成
发布、复核、呈现与确认的权威台账：

- 原文通知只认竞赛办公室的发布身份；字幕席集齐几种语言的批准也
  不能代替通知身份，显示名称相近的译制改稿不会被当成赛务发布。
- 正式译文需要有效译制身份、该语言的独立复核身份，并指向仍适用
  于所选发布时段的原文版本；甲节目的批准不能用于乙节目。
- 终端按各自登记的能力区分正式消息、普通字幕、原文回退和已撤回
  信息，并从自己实际收到的位置续读；无法替换的旧画面不会被说成
  已经更正。
- 观众确认指向具体版本、按本人凭据去重；是否接续旧确认由办公室
  在新版本上明确声明，实质变更必须看过新版后重新确认。
"""
import argparse
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlsplit

UNKNOWN = "unknown"


def _known(value):
    """来源用 unknown 表示尚不能确认，按缺失处理。"""
    return None if value in (None, UNKNOWN) else value


def _covers(start, end, moment):
    """时段含起点、不含终点。"""
    return start <= moment < end


class ProgrammeTextService:
    """发布、复核、呈现与确认的权威台账。"""

    def __init__(self):
        self.reset()

    def reset(self):
        """清空台账，供反复开展直播演练。"""
        self.programmes = {}       # 节目 -> {"ends": 结束时刻}
        self.origins = {}          # 来件编号 -> 办公室发布身份
        self.assignments = {}      # 来件编号 -> 语言台委派单
        self.terminals = {}        # 终端编号 -> 登记能力与语言偏好
        self.proofs = {}           # 来件编号 -> 观众本人凭据
        self.notices = {}          # 通知编号 -> {"revisions": {版本: 条目}}
        self.notice_records = {}   # 来件编号 -> (通知编号, 版本)
        self.translations = {}     # 来件编号 -> 译文及受理结论
        self.reviews = {}          # 来件编号 -> 复核及有效性
        self.captions = {}         # 来件编号 -> 普通字幕
        self.receipts = {}         # (终端, 流水号) -> 合并后的回执
        self.receipt_records = {}  # 来件编号 -> (终端, 流水号)
        self.confirms = {}         # 来件编号 -> 观众确认及有效性
        self.events = {}           # 终端 -> 按序排列的下行事件（供续读）
        self.audit = []            # 全部来件的处理结论
        self._official = {}        # (通知, 版本, 语言) -> 正式译文来件编号
        self._seen = set()

    # ------------------------------------------------------------------
    # 来件受理
    # ------------------------------------------------------------------
    def ingest(self, record):
        """受理一份来件，返回处理结论；被拒的来件也留痕。"""
        record_id = record.get("record_id")
        kind = record.get("kind")
        if not record_id:
            effect = {"record": None, "kind": kind, "accepted": False,
                      "reasons": ["缺少来件编号"]}
        elif record_id in self._seen:
            effect = {"record": record_id, "kind": kind, "accepted": False,
                      "reasons": ["重复来件"]}
        else:
            self._seen.add(record_id)
            method = getattr(self, "_take_%s" % str(kind).replace("-", "_"), None)
            if method is None:
                effect = {"record": record_id, "kind": kind, "accepted": False,
                          "reasons": ["未知来件类型"]}
            else:
                effect = method(record)
        self.audit.append(effect)
        return effect

    def _refuse(self, record, *reasons):
        return {"record": record.get("record_id"), "kind": record.get("kind"),
                "accepted": False, "reasons": list(reasons)}

    def _link(self, record, mapping):
        """在关联来件中找第一个已登记于 mapping 的编号。"""
        for ref in record.get("relates_to", []):
            if ref in mapping:
                return ref
        return None

    def _take_programme(self, record):
        payload = record["payload"]
        self.programmes[payload["programme"]] = {"ends": payload.get("ends")}
        return {"record": record["record_id"], "kind": "programme",
                "accepted": True, "reasons": []}

    def _take_origin(self, record):
        payload = record["payload"]
        programme = self._link(record, self.programmes)
        if programme is None:
            return self._refuse(record, "发布身份未关联节目")
        self.origins[record["record_id"]] = {
            "person": payload["person"], "role": payload.get("role", "author"),
            "programme": programme, "from": payload["from"], "until": payload["until"],
        }
        return {"record": record["record_id"], "kind": "origin",
                "accepted": True, "reasons": []}

    def _take_assignment(self, record):
        payload = record["payload"]
        programme = self._link(record, self.programmes)
        if programme is None:
            parent = self._link(record, self.assignments)
            programme = self.assignments[parent]["programme"] if parent else None
        if programme is None:
            return self._refuse(record, "委派单未关联节目")
        role = payload.get("role", "translate")
        self.assignments[record["record_id"]] = {
            "person": payload["person"], "language": payload.get("language"),
            "role": role, "programme": programme,
            "from": payload["from"], "until": payload["until"],
            "can_confirm": payload.get("can_confirm", role == "review"),
        }
        return {"record": record["record_id"], "kind": "assignment",
                "accepted": True, "reasons": [], "programme": programme}

    def _take_terminal(self, record):
        payload = record["payload"]
        programme = self._link(record, self.programmes)
        if programme is None:
            return self._refuse(record, "终端未关联节目")
        self.terminals[record["record_id"]] = {
            "programme": programme,
            "languages": list(payload.get("languages", [])),
            "can_backfill": bool(payload.get("can_backfill")),
            "supports_fallback": bool(payload.get("supports_fallback")),
            "channel": record.get("source"),
        }
        self.events.setdefault(record["record_id"], [])
        return {"record": record["record_id"], "kind": "terminal",
                "accepted": True, "reasons": [], "programme": programme}

    def _take_person_proof(self, record):
        payload = record["payload"]
        self.proofs[record["record_id"]] = {
            "subject": payload["audience_subject"],
            "programme": payload["programme"],
            "expires": payload["expires"],
            "device": payload.get("device"),
        }
        return {"record": record["record_id"], "kind": "person-proof",
                "accepted": True, "reasons": []}

    def _take_notice(self, record):
        payload = record["payload"]
        origin_id = self._link(record, self.origins)
        if origin_id is None:
            return self._refuse(record, "缺少竞赛办公室发布身份，译制批准不能代替通知身份")
        origin = self.origins[origin_id]
        observed = record["observed"]
        if not _covers(origin["from"], origin["until"], observed):
            return self._refuse(record, "发布身份不在有效期")
        notice = payload["notice"]
        revision = payload["revision"]
        book = self.notices.setdefault(notice, {"revisions": {}})
        if revision in book["revisions"]:
            return self._refuse(record, "通知版本重复")
        previous = self._current_revision(notice)
        entry = {
            "record": record["record_id"], "notice": notice, "revision": revision,
            "programme": origin["programme"], "author": origin_id,
            "from": payload["from"], "until": payload["until"],
            "requires_ack": bool(payload.get("requires_ack")),
            "carry_ack": bool(payload.get("carry_ack")),
            "text": payload.get("text"), "observed": observed,
            "supersedes": previous["revision"] if previous else None,
        }
        book["revisions"][revision] = entry
        self.notice_records[record["record_id"]] = (notice, revision)
        self._announce(entry, previous)
        return {"record": record["record_id"], "kind": "notice", "accepted": True,
                "reasons": [], "notice": notice, "revision": revision,
                "supersedes": entry["supersedes"]}

    def _take_translation(self, record):
        payload = record["payload"]
        reasons = []
        assignment_id = self._link(record, self.assignments)
        assignment = self.assignments.get(assignment_id) if assignment_id else None
        received_at = _known(payload.get("auth_received_at"))
        if assignment is None:
            reasons.append("缺少译制委派")
        else:
            if assignment["role"] != "translate":
                reasons.append("委派不含译制身份")
            if payload.get("language") != assignment["language"]:
                reasons.append("译文语言与委派不符")
            # 以实际受理时刻核定授权区间，不信任来件自称的制作时间
            if received_at is None or not _covers(assignment["from"], assignment["until"], received_at):
                reasons.append("受理时刻不在委派工作区间")
        notice = revision = programme = None
        notice_ref = self._link(record, self.notice_records)
        if notice_ref is None:
            reasons.append("未指向原文版本")
        else:
            notice, revision = self.notice_records[notice_ref]
            programme = self.notices[notice]["revisions"][revision]["programme"]
            moment = received_at if received_at is not None else record["observed"]
            current = self._current_revision(notice, at=moment)
            if current is None or current["revision"] != revision:
                reasons.append("译文未指向仍适用于发布时段的原文版本")
            if assignment is not None and assignment["programme"] != programme:
                reasons.append("译制委派属于其他节目")
        accepted = not reasons
        self.translations[record["record_id"]] = {
            "record": record["record_id"], "notice": notice, "revision": revision,
            "programme": programme, "language": payload.get("language"),
            "text": payload.get("text"), "source_ref": payload.get("source_ref"),
            "auth_received_at": received_at, "observed": record["observed"],
            "translator": assignment["person"] if assignment else None,
            "assignment": assignment_id, "accepted": accepted, "reasons": reasons,
        }
        return {"record": record["record_id"], "kind": "translation",
                "accepted": accepted, "reasons": reasons,
                "notice": notice, "revision": revision}

    def _take_language_review(self, record):
        payload = record["payload"]
        reasons = []
        translation_id = self._link(record, self.translations)
        translation = self.translations.get(translation_id) if translation_id else None
        assignment_id = self._link(record, self.assignments)
        assignment = self.assignments.get(assignment_id) if assignment_id else None
        reviewed_at = payload.get("reviewed_at", record["observed"])
        if translation is None:
            reasons.append("复核未指向已登记译文")
        elif not translation["accepted"]:
            reasons.append("译文未受理，复核不能生效")
        if assignment is None:
            reasons.append("缺少复核委派")
        else:
            if not assignment["can_confirm"]:
                reasons.append("委派不允许确认正式译文")
            if translation is not None:
                if assignment["language"] != translation["language"]:
                    reasons.append("复核语言与译文不符")
                if assignment["programme"] != translation["programme"]:
                    reasons.append("复核委派属于其他节目")
                if assignment["person"] == translation["translator"]:
                    reasons.append("复核身份与译制身份不独立")
            if not _covers(assignment["from"], assignment["until"], reviewed_at):
                reasons.append("复核时刻不在委派工作区间")
        if translation is not None and translation["accepted"]:
            current = self._current_revision(translation["notice"], at=reviewed_at)
            if current is None or current["revision"] != translation["revision"]:
                reasons.append("原文版本已更新，旧版译文不能新发")
        valid = not reasons
        decision = payload.get("decision", "approve")
        self.reviews[record["record_id"]] = {
            "record": record["record_id"], "translation": translation_id,
            "reviewer": assignment["person"] if assignment else None,
            "assignment": assignment_id, "reviewed_at": reviewed_at,
            "decision": decision, "valid": valid, "reasons": reasons,
        }
        official = False
        if valid and decision == "approve" and translation is not None:
            key = (translation["notice"], translation["revision"], translation["language"])
            self._official[key] = translation["record"]
            official = True
            self._release(translation, reviewed_at)
        return {"record": record["record_id"], "kind": "language-review",
                "accepted": valid, "reasons": reasons, "official": official}

    def _take_caption(self, record):
        payload = record["payload"]
        reasons = []
        assignment_id = self._link(record, self.assignments)
        assignment = self.assignments.get(assignment_id) if assignment_id else None
        if assignment is None:
            reasons.append("缺少译制委派")
        else:
            if assignment["programme"] != payload.get("programme"):
                reasons.append("字幕节目与委派不符")
            if not _covers(assignment["from"], assignment["until"], record["observed"]):
                reasons.append("字幕送达时刻不在委派工作区间")
        accepted = not reasons
        self.captions[record["record_id"]] = {
            "record": record["record_id"], "programme": payload.get("programme"),
            "play_at": payload.get("play_at"), "text": payload.get("text"),
            "translator": assignment["person"] if assignment else None,
            "accepted": accepted, "reasons": reasons,
        }
        if accepted:
            for terminal_id, terminal in self.terminals.items():
                if terminal["programme"] != payload.get("programme"):
                    continue
                self._emit(terminal_id, {
                    "kind": "caption", "at": record["observed"],
                    "record": record["record_id"],
                    "play_at": payload.get("play_at"), "text": payload.get("text"),
                })
        return {"record": record["record_id"], "kind": "caption",
                "accepted": accepted, "reasons": reasons}

    def _take_receipt(self, record):
        payload = record["payload"]
        parent = self._link(record, self.receipt_records)
        if parent is not None:
            # 同一业务流水的补充记录：只合并实际收到/呈现的信息
            key = self.receipt_records[parent]
            self._merge_receipt(self.receipts[key], payload)
            self.receipts[key]["records"].append(record["record_id"])
            self.receipt_records[record["record_id"]] = key
            return {"record": record["record_id"], "kind": "receipt",
                    "accepted": True, "reasons": [], "merged": True,
                    "terminal": key[0], "receipt": key[1]}
        terminal_id = self._link(record, self.terminals)
        review_id = self._link(record, self.reviews)
        reasons = []
        if terminal_id is None:
            reasons.append("回执未关联终端")
        if review_id is None:
            reasons.append("回执未关联复核记录")
        if reasons:
            return self._refuse(record, *reasons)
        review = self.reviews[review_id]
        translation = self.translations[review["translation"]]
        warnings = []
        if not review["valid"]:
            warnings.append("回执引用的复核无效")
        if payload.get("revision") not in (None, translation["revision"]):
            warnings.append("回执版本与译文版本不符")
        key = (terminal_id, payload["receipt"])
        if key in self.receipts:
            self._merge_receipt(self.receipts[key], payload)
            self.receipts[key]["records"].append(record["record_id"])
            merged = True
        else:
            self.receipts[key] = {
                "terminal": terminal_id, "receipt": payload["receipt"],
                "notice": translation["notice"], "revision": translation["revision"],
                "language": translation["language"],
                "received_at": _known(payload.get("received_at")),
                "view_time": _known(payload.get("view_time")),
                "state": _known(payload.get("state")) or UNKNOWN,
                "records": [record["record_id"]],
            }
            merged = False
        self.receipt_records[record["record_id"]] = key
        return {"record": record["record_id"], "kind": "receipt", "accepted": True,
                "reasons": [], "merged": merged, "warnings": warnings,
                "terminal": terminal_id, "receipt": payload["receipt"]}

    def _merge_receipt(self, entry, payload):
        state = _known(payload.get("state"))
        if state is not None:
            entry["state"] = state
        view_time = _known(payload.get("view_time"))
        if view_time is not None:
            entry["view_time"] = view_time
        received_at = _known(payload.get("received_at"))
        if entry["received_at"] is None and received_at is not None:
            entry["received_at"] = received_at

    def _take_confirm(self, record):
        payload = record["payload"]
        reasons = []
        receipt_id = self._link(record, self.receipt_records)
        proof_id = self._link(record, self.proofs)
        receipt = self.receipts.get(self.receipt_records[receipt_id]) if receipt_id else None
        proof = self.proofs.get(proof_id) if proof_id else None
        if receipt is None:
            reasons.append("确认未关联终端回执")
        if proof is None:
            reasons.append("确认缺少本次节目登记的本人凭据")
        if receipt is not None and proof is not None:
            entry = self.notices[receipt["notice"]]["revisions"][receipt["revision"]]
            if proof["programme"] != entry["programme"]:
                reasons.append("凭据不属于本节目")
            if (payload.get("notice"), payload.get("revision")) != (receipt["notice"], receipt["revision"]):
                reasons.append("确认未指向该次正式内容")
            if proof["device"] != receipt["terminal"]:
                reasons.append("确认设备与回执终端不符")
            confirmed_at = payload.get("confirmed_at", record["observed"])
            if confirmed_at > proof["expires"]:
                reasons.append("本人凭据已过期")
        valid = not reasons
        self.confirms[record["record_id"]] = {
            "record": record["record_id"],
            "notice": payload.get("notice"), "revision": payload.get("revision"),
            "subject": proof["subject"] if proof else None,
            "confirmed_at": payload.get("confirmed_at", record["observed"]),
            "valid": valid, "reasons": reasons,
        }
        return {"record": record["record_id"], "kind": "confirm",
                "accepted": valid, "reasons": reasons}

    # ------------------------------------------------------------------
    # 下行事件：正式消息、普通字幕、原文回退、已撤回
    # ------------------------------------------------------------------
    def _emit(self, terminal_id, event):
        log = self.events.setdefault(terminal_id, [])
        event = dict(event)
        event["seq"] = len(log) + 1
        log.append(event)

    def _announce(self, entry, previous):
        """原文新版本获准发布：撤回旧版并按终端能力下发新内容。"""
        for terminal_id, terminal in self.terminals.items():
            if terminal["programme"] != entry["programme"]:
                continue
            if previous is not None:
                received = self._terminal_received(
                    terminal_id, entry["notice"], previous["revision"])
                self._emit(terminal_id, {
                    "kind": "withdrawn", "at": entry["observed"],
                    "notice": entry["notice"], "revision": previous["revision"],
                    "reason": "原文已更正", "received": received,
                    "past_slot": self._past_slot(terminal, received),
                })
            self._deliver(terminal_id, terminal, entry)

    def _deliver(self, terminal_id, terminal, entry):
        window = [entry["from"], entry["until"]]
        base = {"at": entry["observed"], "notice": entry["notice"],
                "revision": entry["revision"], "window": window,
                "requires_ack": entry["requires_ack"]}
        if "zh" in terminal["languages"]:
            # 终端登记了中文：直接呈现原文正式消息，无需回退
            self._emit(terminal_id, dict(base, kind="official", language="zh",
                                         text=entry["text"],
                                         supersedes_fallback=False))
            return
        for language in terminal["languages"]:
            official = self._official.get((entry["notice"], entry["revision"], language))
            if official is not None:
                translation = self.translations[official]
                self._emit(terminal_id, dict(base, kind="official",
                                             language=language,
                                             text=translation["text"],
                                             supersedes_fallback=False))
            elif terminal["supports_fallback"]:
                self._emit(terminal_id, dict(base, kind="fallback", language="zh",
                                             for_language=language, text=entry["text"]))

    def _release(self, translation, at):
        """译文经独立复核成为正式译文：送达登记了该语言的终端。"""
        notice, revision, language = (
            translation["notice"], translation["revision"], translation["language"])
        entry = self.notices[notice]["revisions"][revision]
        for terminal_id, terminal in self.terminals.items():
            if terminal["programme"] != translation["programme"]:
                continue
            if language not in terminal["languages"]:
                continue
            had_fallback = any(
                event["kind"] == "fallback" and event.get("notice") == notice
                and event.get("revision") == revision
                and event.get("for_language") == language
                for event in self.events.get(terminal_id, []))
            self._emit(terminal_id, {
                "kind": "official", "at": at, "notice": notice,
                "revision": revision, "language": language,
                "text": translation["text"],
                "window": [entry["from"], entry["until"]],
                "requires_ack": entry["requires_ack"],
                "supersedes_fallback": had_fallback,
            })

    def _past_slot(self, terminal, received):
        """无法替换的旧画面不能说成已经更正。"""
        if not received:
            return "none"
        return "replaceable" if terminal["can_backfill"] else "fixed"

    def _terminal_received(self, terminal_id, notice, revision):
        return any(
            key[0] == terminal_id and entry["notice"] == notice
            and entry["revision"] == revision
            for key, entry in self.receipts.items())

    def _current_revision(self, notice, at=None):
        book = self.notices.get(notice)
        if not book:
            return None
        eligible = [entry for entry in book["revisions"].values()
                    if at is None or entry["observed"] <= at]
        if not eligible:
            return None
        return max(eligible, key=lambda entry: entry["revision"])

    # ------------------------------------------------------------------
    # 查询视图
    # ------------------------------------------------------------------
    def acknowledgements(self, notice):
        """各版本确认人数：按本人凭据去重，是否接续由办公室声明。"""
        book = self.notices.get(notice)
        if book is None:
            return None
        result = {}
        carried = set()
        for revision in sorted(book["revisions"]):
            entry = book["revisions"][revision]
            direct = {confirm["subject"] for confirm in self.confirms.values()
                      if confirm["valid"] and confirm["notice"] == notice
                      and confirm["revision"] == revision}
            effective = set(direct)
            if entry["carry_ack"]:
                effective |= carried
            result[revision] = {
                "requires_ack": entry["requires_ack"],
                "carry_ack": entry["carry_ack"],
                "direct": len(direct),
                "carried": len(effective - direct),
                "effective": len(effective),
            }
            carried = effective
        return result

    def message_view(self, notice):
        """场馆主管视角：权威来源、尚缺复核、实际呈现频道、确认人数。"""
        book = self.notices.get(notice)
        if book is None:
            return None
        current = self._current_revision(notice)
        origin = self.origins[current["author"]]
        programme = current["programme"]
        needed = sorted({language for terminal in self.terminals.values()
                         if terminal["programme"] == programme
                         for language in terminal["languages"] if language != "zh"})
        review_status = {}
        for language in needed:
            key = (notice, current["revision"], language)
            if key in self._official:
                status = "official"
            elif any(item["accepted"] and item["notice"] == notice
                     and item["revision"] == current["revision"]
                     and item["language"] == language
                     for item in self.translations.values()):
                status = "pending"
            else:
                status = "missing"
            review_status[language] = status
        channels = {}
        for (terminal_id, receipt_id), entry in self.receipts.items():
            if entry["notice"] != notice:
                continue
            slot = channels.setdefault(terminal_id, {
                "channel": self.terminals[terminal_id]["channel"], "receipts": []})
            slot["receipts"].append({
                "receipt": receipt_id, "revision": entry["revision"],
                "state": entry["state"], "view_time": entry["view_time"],
                "received_at": entry["received_at"]})
        revisions = []
        for revision in sorted(book["revisions"]):
            entry = book["revisions"][revision]
            revisions.append({
                "revision": revision, "window": [entry["from"], entry["until"]],
                "requires_ack": entry["requires_ack"],
                "carry_ack": entry["carry_ack"], "text": entry["text"],
                "observed": entry["observed"], "author": entry["author"],
                "status": "current" if entry is current else "superseded",
            })
        return {
            "notice": notice, "programme": programme,
            "authority": {
                "person": origin["person"], "role": origin["role"],
                "from": origin["from"], "until": origin["until"],
                "record": current["author"], "channel": "office",
            },
            "current_revision": current["revision"],
            "revisions": revisions,
            "languages_needed": needed,
            "review_status": review_status,
            "missing_review": [language for language, status in review_status.items()
                               if status != "official"],
            "channels": channels,
            "acknowledgements": self.acknowledgements(notice),
        }

    def desk_view(self, person):
        """译制方视角：只看自己委派内的字幕、译文与交接状态。"""
        mine = {rid: item for rid, item in self.assignments.items()
                if item["person"] == person}
        if not mine:
            return None
        scope = {(item["programme"], item["language"]) for item in mine.values()}
        programmes = {programme for programme, _ in scope}
        translations = []
        for item in self.translations.values():
            if (item["programme"], item["language"]) not in scope:
                continue
            reviews = [review for review in self.reviews.values()
                       if review["translation"] == item["record"]]
            translations.append({
                "record": item["record"], "notice": item["notice"],
                "revision": item["revision"], "language": item["language"],
                "translator": item["translator"], "accepted": item["accepted"],
                "reasons": item["reasons"],
                "official": self._official.get(
                    (item["notice"], item["revision"], item["language"])) == item["record"],
                "reviews": [{"record": review["record"],
                             "reviewer": review["reviewer"],
                             "decision": review["decision"],
                             "valid": review["valid"],
                             "reasons": review["reasons"]} for review in reviews],
            })
        captions = [{"record": item["record"], "programme": item["programme"],
                     "play_at": item["play_at"], "text": item["text"],
                     "by": item["translator"], "accepted": item["accepted"]}
                    for item in self.captions.values()
                    if item["programme"] in programmes]
        return {
            "person": person,
            "assignments": [dict(item, record=rid) for rid, item in mine.items()],
            "captions": captions,
            "translations": translations,
            "handover": {
                "pending_review": [item["record"] for item in translations
                                   if item["accepted"] and not item["official"]],
                "rejected": [item["record"] for item in translations
                             if not item["accepted"]],
                "predecessor_items": [item["record"] for item in translations
                                      if item["translator"] != person],
            },
        }

    def feed(self, terminal_id, after=0):
        """终端续读：只返回该终端实际位置之后的事件。"""
        log = self.events.get(terminal_id)
        if log is None:
            return None
        return {"terminal": terminal_id,
                "events": [event for event in log if event["seq"] > after],
                "next": len(log)}


# ----------------------------------------------------------------------
# 本地发布与接收接口
# ----------------------------------------------------------------------
def handler(service):
    class Api(BaseHTTPRequestHandler):
        def _reply(self, status, body):
            encoded = json.dumps(body, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(encoded)))
            self.end_headers()
            self.wfile.write(encoded)

        def _payload(self):
            length = int(self.headers.get("Content-Length") or 0)
            if not length:
                return None
            return json.loads(self.rfile.read(length).decode("utf-8"))

        def log_message(self, *args):
            pass

        def do_POST(self):
            request = urlsplit(self.path)
            if request.path == "/reset":
                service.reset()
                payload = self._payload() or {}
                records = payload.get("records", [])
                effects = [service.ingest(record) for record in records]
                self._reply(200, {"reset": True, "ingested": len(effects)})
                return
            if request.path == "/ingest":
                payload = self._payload()
                if isinstance(payload, list):
                    self._reply(200, [service.ingest(record) for record in payload])
                elif isinstance(payload, dict):
                    self._reply(200, service.ingest(payload))
                else:
                    self._reply(400, {"message": "来件应为对象或数组"})
                return
            self._reply(404, {"message": "未找到接口"})

        def do_GET(self):
            request = urlsplit(self.path)
            parts = [unquote(part) for part in request.path.split("/") if part]
            if parts == ["terminals"]:
                self._reply(200, sorted(service.terminals))
                return
            if len(parts) == 3 and parts[0] == "terminals" and parts[2] == "feed":
                query = parse_qs(request.query)
                try:
                    after = int(query.get("after", ["0"])[0])
                except ValueError:
                    self._reply(400, {"message": "续读位置应为整数"})
                    return
                result = service.feed(parts[1], after)
                if result is None:
                    self._reply(404, {"message": "未登记该终端"})
                    return
                self._reply(200, result)
                return
            if len(parts) == 2 and parts[0] == "messages":
                view = service.message_view(parts[1])
                if view is None:
                    self._reply(404, {"message": "未登记该消息"})
                    return
                self._reply(200, view)
                return
            if len(parts) == 2 and parts[0] == "desks":
                view = service.desk_view(parts[1])
                if view is None:
                    self._reply(404, {"message": "未登记该译制身份"})
                    return
                self._reply(200, view)
                return
            if parts == ["audit"]:
                self._reply(200, service.audit)
                return
            self._reply(404, {"message": "未找到接口"})

    return Api


def serve(host, port, service=None):
    """启动本地节目文字服务。"""
    service = service or ProgrammeTextService()
    server = ThreadingHTTPServer((host, port), handler(service))
    server.text_service = service
    return server


def main():
    parser = argparse.ArgumentParser(description="本地节目文字服务")
    parser.add_argument("--port", default=8092, type=int, help="本机监听端口")
    parser.add_argument("--load", help="启动时载入的合成来件（JSONL）")
    args = parser.parse_args()
    service = ProgrammeTextService()
    if args.load:
        lines = Path(args.load).read_text(encoding="utf-8").splitlines()
        for line in lines:
            if line.strip():
                service.ingest(json.loads(line))
    with serve("127.0.0.1", args.port, service) as server:
        print(f"本地节目文字服务端口 {server.server_address[1]}", flush=True)
        server.serve_forever()


if __name__ == "__main__":
    main()
