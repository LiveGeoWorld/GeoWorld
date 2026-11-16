"""Resolve the Region Stage 2 calendar reference before static task construction."""

import json
import unicodedata
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from shared.io import read_json, write_json
from task_module.task_types.safety_planning.calendar_data import CALENDAR_ROOT

from .wikivoyage_source_pipeline import build_stage2_assessment_request, validate_calendar_reference


# Names identify a calendar observance, independently of the rule or task using it.
_CITY_ALIASES = {
    "singapore_singapore": (
        ("春节", "农历新年", "Lunar New Year", "Chinese New Year", "Chinese New Year's Day"),
    ),
    "shanghai_smoke": (
        ("春节", "农历新年", "Lunar New Year", "Chinese New Year", "Spring Festival"),
        ("元旦", "New Year", "New Year's Day"),
        ("端午节", "Dragon Boat Festival"),
        ("中秋节", "Mid-Autumn Festival"),
        ("国庆节", "National Day"),
    ),
}
_COMMON_ALIASES = (("元旦", "New Year's Day"), ("圣诞节", "Christmas", "Christmas Day"))


def _name(value):
    return " ".join(unicodedata.normalize("NFKC", value).replace("’", "'").casefold().split())


class CalendarSelectionError(ValueError):
    """The selected rule cannot be scheduled using the frozen calendar."""


class StaticRegionCalendar:
    def __init__(self, city_id, assessment_path, snapshot_path, catalog, client, audit,
                 *, calendar_root=CALENDAR_ROOT):
        self.city_id = city_id
        self.assessment_path = Path(assessment_path)
        self.snapshot_path = Path(snapshot_path)
        self.catalog = catalog
        self.client = client
        self.audit = audit
        self.calendar_root = Path(calendar_root)
        self.calendars = {}
        self.evidence = None
        self.resolved = {}

    def _calendar(self, year):
        if year not in self.calendars:
            root = self.calendar_root.parent / str(year)
            festivals = read_json(root / "festivals.json")["cities"][self.city_id]["festivals"]
            periods = read_json(root / "calendar.json")["cities"][self.city_id]["periods"]
            self.calendars[year] = festivals, [
                row for row in periods if row.get("kind", "public_holiday") == "public_holiday"
            ]
        return self.calendars[year]

    def _equivalent_names(self, name):
        normalized = _name(name)
        names = {normalized}
        for group in (*_COMMON_ALIASES, *_CITY_ALIASES.get(self.city_id, ())):
            variants = {_name(item) for item in group}
            if normalized in variants:
                names.update(variants)
        return names

    def _calendar_rows(self, reference, festivals, periods):
        names = self._equivalent_names(reference["name"])
        days = [row for row in festivals if _name(row["name"]) in names]
        holidays = [
            row for row in periods
            if _name(row["name"]).removesuffix(" and applicable monday replacement holiday")
            .removesuffix(" holiday") in names
            or _name(row["name"]) in names
        ]
        return days, holidays

    def _conversation(self, rule, assessment):
        if self.evidence is None:
            snapshot = read_json(self.snapshot_path)
            self.evidence = {
                block["evidence_id"]: {
                    "source_text": str(block.get("source_text") or ""),
                    "source_kind": str(block.get("block_type") or ""),
                }
                for section in snapshot["sections"] for block in section["blocks"]
                if block.get("evidence_id")
            }
        input_blocks = [self.evidence[ref] for ref in rule["evidence_refs"]]
        request = build_stage2_assessment_request(rule, {"blocks": input_blocks}, self.catalog)
        original = {key: assessment[key] for key in (
            "atomicity", "checks", "affected_poi_type_indexes", "poi_retrieval_phrases",
            "task_source_eligible", "reason", "calendar_reference",
        ) if key in assessment}
        return [
            {"role": "system", "content": request["system_prompt"]},
            {"role": "user", "content": json.dumps(request["input"], ensure_ascii=False)},
            {"role": "assistant", "content": json.dumps(original, ensure_ascii=False)},
        ]

    def _repair(self, messages, feedback, rule_id, attempt):
        messages.append({"role": "user", "content": feedback})
        entry = {"rule_id": rule_id, "attempt": attempt, "feedback": feedback}
        try:
            response = self.client.call_chat(messages, extra={"response_format": {"type": "json_object"}})
            raw = response["choices"][0]["message"]["content"]
            entry["output"] = raw
            messages.append({"role": "assistant", "content": raw})
            output = json.loads(raw)
            if not isinstance(output, dict) or output.keys() != {"calendar_reference"}:
                raise ValueError("返回只含 calendar_reference 的 JSON 对象")
            reference = output["calendar_reference"]
            validate_calendar_reference(reference)
            return reference
        except (KeyError, IndexError, TypeError, ValueError, RuntimeError, OSError) as exc:
            entry["error"] = str(exc)
            raise ValueError(str(exc)) from exc
        finally:
            self.audit(entry)

    def _save_reference(self, rule_id, reference):
        # Read immediately before writing so existing review fields are preserved.
        asset = read_json(self.assessment_path)
        row = next((row for row in asset["assessments"] if row["rule_id"] == rule_id), None)
        if row is None or row.get("atomicity") != "atomic":
            raise CalendarSelectionError("Stage 2 assessment missing or no longer atomic")
        row["calendar_reference"] = reference
        write_json(self.assessment_path, asset)

    def allowed_dates(self, rule, assessment, year):
        key = (rule["rule_id"], year)
        if key not in self.resolved:
            self.resolved[key] = self._resolve(rule, assessment, year)
        return self.resolved[key]

    def _resolve(self, rule, assessment, year):
        has_reference = "calendar_reference" in assessment
        reference = assessment.get("calendar_reference")
        if has_reference and reference is None:
            return None
        rule_id = rule["rule_id"]
        calendar = None
        messages = None
        error = ""
        reason = "缺少 calendar_reference"
        reply_names = None
        for attempts in range(4):
            if has_reference and not error:
                if reference is None:
                    self._save_reference(rule_id, None)
                    return None
                if calendar is None:
                    calendar = self._calendar(year)
                festivals, periods = calendar
                if not festivals:
                    raise CalendarSelectionError("No festival entries for the construction city and year")
                days, holidays = self._calendar_rows(reference, festivals, periods)
                if len({row["date"] for row in days}) == 1:
                    allowed = self._days(reference, days, holidays, year)
                    if assessment.get("calendar_reference") != reference or "calendar_reference" not in assessment:
                        self._save_reference(rule_id, reference)
                    return allowed
                reason = "未找到唯一的节日当天记录"
                names = sorted({row["name"] for row in festivals})
                reply_names = names
                feedback = (f"你上一轮输出的 calendar_reference.name 为 {reference['name']!r}。"
                            f"该值在 {self.city_id} {year} 年的冻结日历中{reason}。"
                            "请按原准则从以下名称重选同一个节日，只返回 calendar_reference，保留原 kind。"
                            "名单中没有对应节日时返回 {\"calendar_reference\":null}。\n"
                            + json.dumps(names, ensure_ascii=False))
            elif reply_names is not None:
                feedback = (f"上一轮修正无效：{error}。请修正 calendar_reference.name，保留原 kind。"
                            "只返回 calendar_reference。没有对应节日时整体返回 null。\n"
                            + json.dumps(reply_names, ensure_ascii=False))
            else:
                feedback = ("上一份评估缺少有效的 calendar_reference。请按原准则及其引用证据，"
                            "只返回包含 calendar_reference 的 JSON 对象。"
                            '无节日时间限制时返回 {"calendar_reference":null}。'
                            "有时间限制时，calendar_reference 仅包含 name 和 kind。")
                if error:
                    feedback += f" 上一轮返回无效：{error}。"
            if attempts == 3:
                raise CalendarSelectionError("calendar_reference feedback exhausted: " + (error or reason))
            if messages is None:
                messages = self._conversation(rule, assessment)
            try:
                modified = self._repair(messages, feedback, rule_id, attempts + 1)
                if reply_names is not None:
                    if modified is None:
                        raise CalendarSelectionError("No corresponding festival in the frozen calendar")
                    if modified["kind"] != reference["kind"] or modified["name"] not in reply_names:
                        raise ValueError("保留 kind，并使用名单中的节日名称")
            except CalendarSelectionError:
                raise
            except ValueError as exc:
                error = str(exc)
                continue
            has_reference = True
            reference = modified
            error = ""

    def _days(self, reference, days, holidays, year):
        festival_day = date.fromisoformat(days[0]["date"])
        if festival_day.year != year:
            raise CalendarSelectionError("Festival day is outside the construction year")
        if reference["kind"] == "festival_day":
            return (festival_day,)
        ranges = {(date.fromisoformat(row["start"]), date.fromisoformat(row["end"])) for row in holidays}
        if len(ranges) != 1:
            raise CalendarSelectionError("No unique public holiday interval")
        first, last = next(iter(ranges))
        if not first <= festival_day <= last or first.year != year or last.year != year:
            raise CalendarSelectionError("Festival day and public holiday interval disagree")
        period_days = tuple(first + timedelta(days=offset) for offset in range((last - first).days + 1))
        allowed = period_days if reference["kind"] is None else tuple(day for day in period_days if day != festival_day)
        if not allowed:
            raise CalendarSelectionError("Public holiday has no day besides the festival day")
        return allowed


def apply_calendar_date(context, day):
    start = datetime.fromisoformat(context["instruction_time"])
    end = datetime.fromisoformat(context["episode_end"])
    selected = datetime.combine(day, start.time(), ZoneInfo(context["timezone"]))
    return {
        **context,
        "instruction_time": selected.isoformat(),
        "episode_start": selected.isoformat(),
        "episode_end": (selected + (end - start)).isoformat(),
        "source": "region_calendar_assignment_v1",
    }
