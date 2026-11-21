"""Form/answer parsing and the item-analysis engine.

The engine is deliberately pure: it takes the current forms, the first and
second answer scans and human review decisions, and returns a complete,
deterministic snapshot.  The caller persists that snapshot in one transaction
together with the change that triggered it, so forms, mapping corrections,
rescan uploads, review decisions and statistics always become visible at the
same moment.
"""
from __future__ import annotations

import csv
import io
import json
import re
from collections import OrderedDict


class ValidationError(ValueError):
    """Raised for bad CSV input or an invalid form/mapping edit."""


# --------------------------------------------------------------------------
# CSV parsing
# --------------------------------------------------------------------------

FORM_HEADERS = {
    "q_no": {"题号", "卷式题号", "印刷题号", "q_no", "qno", "question", "题号\n"},
    "letter": {"选项字母", "字母", "涂选字母", "option", "letter", "选项"},
    "std_code": {"标准题码", "题码", "标准题号", "std_code", "code", "standard_code"},
    "std_option": {"标准选项", "标准答案选项", "std_option", "standard_option"},
}
ANSWER_HEADERS = {
    "card_no": {"卡号", "答题卡号", "卡编号", "card_no", "card", "card_id"},
    "q_no": {"题号", "卷式题号", "印刷题号", "q_no", "qno", "question"},
    "letter": {"涂选字母", "选项字母", "字母", "letter", "option", "作答"},
    "scanned_code": {"实扫题码", "扫描题码", "实扫题号", "scanned_code", "scan_code", "scanned"},
}


def _decode(raw: bytes) -> str:
    for enc in ("utf-8-sig", "utf-8", "gb18030"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    raise ValidationError("无法识别文件编码，请使用 UTF-8 或 GBK 编码的 CSV")


def _norm(value) -> str:
    return (value or "").strip()


def _read_rows(raw: bytes, spec: dict, kind: str):
    """Return (data_rows, text) so callers can persist the decoded CSV."""
    text = _decode(raw)
    reader = csv.reader(io.StringIO(text))
    rows = [[_norm(c) for c in r] for r in reader if any(_norm(c) for c in r)]
    if not rows:
        raise ValidationError(f"{kind}为空")

    def locate(header):
        found = {}
        for idx, cell in enumerate(header):
            key = cell.lower().replace(" ", "")
            if not key:
                continue
            for field, aliases in spec.items():
                if key in {a.lower() for a in aliases} and field not in found:
                    found[field] = idx
        return found

    positions = locate(rows[0])
    if positions:
        missing = [f for f in spec if f not in positions]
        if missing:
            raise ValidationError(f"{kind}缺少列：{', '.join(missing)}")
        data_rows = rows[1:]
    else:
        # Headerless file: accept the canonical column order.
        positions = {field: i for i, field in enumerate(spec)}
        data_rows = rows

    out = []
    for r in data_rows:
        out.append(tuple(r[positions[f]] if positions[f] < len(r) else "" for f in spec))
    return out, text


def decode_csv(raw: bytes) -> str:
    """Decode an uploaded CSV to text so job payloads stay UTF-8 safe."""
    return _decode(raw)


def validate_form_rows(rows):
    """Validate one form's mapping rows. Returns the same rows on success."""
    seen = set()
    q_to_code: dict[str, str] = {}
    code_to_q: dict[str, str] = {}
    code_letters: dict[str, dict[str, str]] = {}
    for q_no, letter, std_code, std_option in rows:
        if not q_no or not letter:
            raise ValidationError(f"卷式行缺少题号或选项字母：{q_no or '?'}/{letter or '?'}")
        if not std_code or not std_option:
            raise ValidationError(f"卷式行缺少标准题码或标准选项：{q_no}/{letter}")
        if (q_no, letter) in seen:
            raise ValidationError(f"卷式内题号 {q_no} 的选项 {letter} 重复")
        seen.add((q_no, letter))
        if q_to_code.setdefault(q_no, std_code) != std_code:
            raise ValidationError(
                f"卷式内题号 {q_no} 映射到多个标准题码（{q_to_code[q_no]} / {std_code}）"
            )
        if code_to_q.setdefault(std_code, q_no) != q_no:
            raise ValidationError(
                f"标准题码 {std_code} 在本卷出现多次（题号 {code_to_q[std_code]} / {q_no}）"
            )
        letters = code_letters.setdefault(std_code, {})
        if std_option in letters:
            raise ValidationError(
                f"标准题码 {std_code} 的标准选项 {std_option} 重复"
            )
        letters[std_option] = letter
    return rows


def parse_form_csv(raw: bytes):
    """Return [(q_no, letter, std_code, std_option), ...] validated per form."""
    rows, _ = _read_rows(raw, FORM_HEADERS, "卷式 CSV")
    if not rows:
        raise ValidationError("卷式 CSV 没有数据行")
    return validate_form_rows(rows)


def parse_answer_csv(raw: bytes, existing_pairs=None):
    """Return [{card_no, q_no, letter, scanned_code}, ...].

    ``existing_pairs`` (used for rescan CSVs): when given, every (card_no,
    q_no) must already exist, and no pair may be repeated within the file.
    """
    rows, _ = _read_rows(raw, ANSWER_HEADERS, "答题 CSV")
    if not rows:
        raise ValidationError("答题 CSV 没有数据行")
    seen = set()
    out = []
    for card_no, q_no, letter, scanned in rows:
        if not card_no or not q_no:
            raise ValidationError("答题行缺少卡号或题号")
        if (card_no, q_no) in seen:
            raise ValidationError(f"卡号 {card_no} 的题号 {q_no} 出现多行")
        seen.add((card_no, q_no))
        if existing_pairs is not None and (card_no, q_no) not in existing_pairs:
            raise ValidationError(
                f"复扫表包含首扫没有的题格：卡号 {card_no} / 题号 {q_no}"
            )
        out.append(
            {"card_no": card_no, "q_no": q_no, "letter": letter, "scanned_code": scanned}
        )
    return out


def parse_rescan_csv(raw: bytes, first_scan: dict):
    """Validate a rescan CSV against the current first scan.

    ``first_scan`` is {card_no: {q_no: row}}.  Only (card_no, q_no) pairs that
    already exist in the first scan are accepted; anything else is rejected so
    a rescan can never introduce a new card or question cell.
    """
    pairs = {(card_no, q_no) for card_no, qs in first_scan.items() for q_no in qs}
    return parse_answer_csv(raw, existing_pairs=pairs)


def load_first_scan(conn):
    cards: dict[str, dict] = {}
    for r in conn.execute(
        "SELECT card_no, q_no, letter, scanned_code FROM answer_rows "
        "ORDER BY card_no, q_no"
    ):
        cards.setdefault(r["card_no"], {})[r["q_no"]] = {
            "letter": r["letter"], "scanned_code": r["scanned_code"],
        }
    return cards


def load_rescan_scan(conn):
    cards: dict[str, dict] = {}
    for r in conn.execute(
        "SELECT card_no, q_no, letter, scanned_code FROM rescan_rows "
        "ORDER BY card_no, q_no"
    ):
        cards.setdefault(r["card_no"], {})[r["q_no"]] = {
            "letter": r["letter"], "scanned_code": r["scanned_code"],
        }
    return cards



# --------------------------------------------------------------------------
# Matching
# --------------------------------------------------------------------------

def _natural_key(text: str):
    return [int(p) if p.isdigit() else p for p in re.split(r"(\d+)", text)]


def build_forms(form_rows) -> "OrderedDict[int, dict]":
    """form_rows: iterable of (form_id, form_name, q_no, letter, std_code, std_option)."""
    forms: "OrderedDict[int, dict]" = OrderedDict()
    for form_id, form_name, q_no, letter, std_code, std_option in form_rows:
        form = forms.setdefault(
            form_id,
            {"id": form_id, "name": form_name, "qmap": {}, "codes": {},
             "options": OrderedDict()},
        )
        entry = form["qmap"].setdefault(
            q_no, {"std_code": std_code, "letters": {}, "rev": {}}
        )
        entry["letters"][letter] = std_option
        entry["rev"][std_option] = letter
        form["codes"][std_code] = q_no
        form["options"].setdefault(std_code, set()).add(std_option)
    return forms


def form_is_compatible(form: dict, card_rows: dict) -> bool:
    """Full-card question numbers match and every non-empty code/letter fits."""
    if set(form["qmap"].keys()) != set(card_rows.keys()):
        return False
    return all(
        row_is_compatible(form, q_no, row) for q_no, row in card_rows.items()
    )


def row_is_compatible(form: dict, q_no: str, row: dict) -> bool:
    """Is one cell's reading (letter + scanned code) possible on this form?"""
    mapping = form["qmap"].get(q_no)
    if mapping is None:
        return False
    if row["scanned_code"] and mapping["std_code"] != row["scanned_code"]:
        return False
    if row["letter"] and row["letter"] not in mapping["letters"]:
        return False
    return True


def row_std_option(form: dict, q_no: str, row: dict) -> str:
    """Normalize a reading to the standard option ('' for a blank answer)."""
    letter = row["letter"]
    if not letter:
        return ""
    return form["qmap"][q_no]["letters"].get(letter, "")


def merge_scans(first: dict, second: dict | None) -> dict:
    """Merge one card's two scans into {q_no: {"first", "second", "differs"}}.

    Cells absent from the rescan file keep the first scan for both readings.
    Only a cell whose stored reading actually differs is a discrepancy.
    """
    merged = {}
    for q_no, row in first.items():
        alt = (second or {}).get(q_no, row)
        merged[q_no] = {
            "first": {"letter": row["letter"], "scanned_code": row["scanned_code"]},
            "second": {"letter": alt["letter"], "scanned_code": alt["scanned_code"]},
            "differs": (row["letter"], row["scanned_code"])
                       != (alt["letter"], alt["scanned_code"]),
        }
    return merged


def cell_readings(cell: dict) -> list[dict]:
    """The candidate readings for one merged cell."""
    if not cell["differs"]:
        return [cell["first"]]
    return [cell["first"], cell["second"]]


def _cell_picks(form: dict, q_no: str, cell: dict) -> list[dict]:
    """Readings at this cell that are compatible with the form."""
    return [r for r in cell_readings(cell) if row_is_compatible(form, q_no, r)]


def card_explanations(forms, merged: dict) -> list[dict]:
    """Enumerate whole-card interpretations without enumerating reading sets.

    An interpretation is one form that can absorb the whole card: for every
    cell at least one of its two readings is compatible with that form.  The
    rows are picked per cell, so even a card whose 30 questions each have two
    usable readings stays linear in the number of forms and questions rather
    than exponential.  ``conflicts`` lists cells where the form is feasible
    but the compatible readings normalize to different standard options.
    """
    card_qs = set(merged)
    out = []
    for form in forms.values():
        if set(form["qmap"].keys()) != card_qs:
            continue
        conflicts = []
        feasible = True
        for q_no, cell in merged.items():
            picks = _cell_picks(form, q_no, cell)
            if not picks:
                feasible = False
                break
            if cell["differs"] and len({row_std_option(form, q_no, r)
                                        for r in picks}) != 1:
                conflicts.append(q_no)
        if not feasible:
            continue
        out.append({
            "form": form,
            "name": form["name"],
            "conflicts": sorted(conflicts, key=_natural_key),
        })
    return out


class Analysis:
    def __init__(self):
        self.question_codes: list[str] = []
        self.options: dict[str, list[str]] = {}
        self.stats: dict[str, dict] = {}
        self.card_results: list[dict] = []
        self.unmatched_cards: list[dict] = []
        self.flagged: list[dict] = []
        self.discrepancies: list[dict] = []
        self.explanations: dict[str, list[dict]] = {}
        self.cards_total = 0
        self.cards_matched = 0

    def summary(self) -> dict:
        return {
            "cards_total": self.cards_total,
            "cards_matched": self.cards_matched,
            "cards_unmatched": len(self.unmatched_cards),
            "questions": len(self.question_codes),
            "flagged_cells": len(self.flagged),
            "cards_with_discrepancy": len(self.explanations),
            "discrepancy_cells": len(self.discrepancies),
        }


def analyse(forms, card_rows_by_card: dict, decisions: dict,
            rescan_rows_by_card: dict | None = None) -> Analysis:
    """Compute the whole analysis snapshot.

    forms: OrderedDict from build_forms
    card_rows_by_card: {card_no: {q_no: {"letter":..., "scanned_code":...}}}
    decisions: {(card_no, std_code): {"resolution":..., "note":...}}
    rescan_rows_by_card: optional second reading, same shape as the first scan;
        cells it omits fall back to the first scan.
    """
    result = Analysis()
    rescan_rows_by_card = rescan_rows_by_card or {}

    # Standard questions and their option universe are defined by live forms.
    codes = set()
    options: dict[str, set[str]] = {}
    for form in forms.values():
        for code, letters in form["options"].items():
            codes.add(code)
            options.setdefault(code, set()).update(letters)
    result.question_codes = sorted(codes, key=_natural_key)
    result.options = {c: sorted(options[c]) for c in result.question_codes}

    for code in result.question_codes:
        result.stats[code] = {
            "counted": 0, "blank": 0, "flagged": 0,
            "options": {o: 0 for o in result.options[code]},
        }

    # A cell absent from the rescan file keeps the first scan for both
    # readings; without any rescan rows no cell differs at all.
    has_rescan = any(rescan_rows_by_card.values())
    result.cards_total = len(card_rows_by_card)
    for card_no in sorted(card_rows_by_card, key=_natural_key):
        merged = merge_scans(
            card_rows_by_card[card_no],
            rescan_rows_by_card.get(card_no) if has_rescan else None,
        )
        explanations = card_explanations(forms, merged)
        differing = [q for q, c in merged.items() if c["differs"]]

        if differing:
            result.explanations[card_no] = [
                {
                    "seq": i,
                    "form_names": e["name"],
                    "usable": 0 if e["conflicts"] else 1,
                    "detail": (
                        "整卡相容，读数唯一" if not e["conflicts"] else
                        "整卡相容，但该解释下读数自相矛盾：题号 "
                        + "、".join(e["conflicts"])
                    ),
                }
                for i, e in enumerate(explanations)
            ]
            for q_no in differing:
                cell = merged[q_no]
                used_in = {"first": [], "second": []}
                for i, e in enumerate(explanations):
                    # Usable = some whole-card interpretation accepts it.  A
                    # conflict elsewhere in the card does not disqualify this
                    # reading; it only makes that other cell uncountable.
                    if row_is_compatible(e["form"], q_no, cell["first"]):
                        used_in["first"].append(i)
                    if row_is_compatible(e["form"], q_no, cell["second"]):
                        used_in["second"].append(i)
                shown = []
                for e in explanations:
                    picks = _cell_picks(e["form"], q_no, cell)
                    answers = {row_std_option(e["form"], q_no, r) for r in picks}
                    if len(answers) == 1:
                        value = next(iter(answers)) or "空"
                    elif not picks:
                        value = "两次读数都不符"
                    else:
                        value = "读数分歧"
                    shown.append(f"{e['name']}→{value}")
                codes = {e["form"]["qmap"][q_no]["std_code"] for e in explanations}
                result.discrepancies.append({
                    "card_no": card_no,
                    "q_no": q_no,
                    "std_code": codes.pop() if len(codes) == 1 else "",
                    "first_letter": cell["first"]["letter"],
                    "first_code": cell["first"]["scanned_code"],
                    "second_letter": cell["second"]["letter"],
                    "second_code": cell["second"]["scanned_code"],
                    "first_usable": bool(used_in["first"]),
                    "second_usable": bool(used_in["second"]),
                    "usable_in": used_in,
                    "detail": "整卡解释：" + ("；".join(shown) if shown else "无"),
                })


        if not explanations:
            detail = (
                "无可相容整卡解释（首扫与复扫的读数无法与任何卷式整卡相容）"
                if has_rescan else
                "无可相容卷式（整卡题号不一致或非空题码/涂选字母不吻合）"
            )
            result.unmatched_cards.append({"card_no": card_no, "detail": detail})
            result.card_results.append(
                {"card_no": card_no, "std_code": "", "status": "unmatched",
                 "std_option": None, "detail": detail}
            )
            continue
        result.cards_matched += 1
        form_names = "/".join(e["name"] for e in explanations)

        for code in result.question_codes:
            stat = result.stats[code]
            decision = decisions.get((card_no, code))

            containing = [e for e in explanations if code in e["form"]["codes"]]
            if not containing:
                # No compatible form printed this question: skip entirely.
                continue

            if len(containing) != len(explanations):
                missing = [e["name"] for e in explanations
                           if code not in e["form"]["codes"]]
                status, option, detail = (
                    "flagged", None,
                    f"部分整卡解释未出该题：{'/'.join(missing)}",
                )
            else:
                # Each form forks into one interpretation per compatible
                # reading of a differing cell.  A question counts only when
                # every interpretation yields one and the same normalized
                # answer; if any interpretation has a choice, or they differ,
                # the cell goes to manual review.
                decided = []
                ambiguous = []
                for e in containing:
                    form = e["form"]
                    q_no = form["codes"][code]
                    answers = {
                        row_std_option(form, q_no, r)
                        for r in _cell_picks(form, q_no, merged[q_no])
                    }
                    if len(answers) == 1:
                        decided.append((e, answers.pop()))
                    else:
                        ambiguous.append(e["name"])

                distinct = {answer for _, answer in decided}
                if not ambiguous and len(distinct) == 1:
                    option = decided[0][1]
                    if option:
                        status, detail = "counted", f"整卡解释：{form_names}"
                    else:
                        status, detail = "blank", (
                            f"整卡解释：{form_names}（空答）"
                        )
                else:
                    if differing:
                        detail = (
                            "两次扫描读数不同，整卡解释未能一致："
                            + _cell_reading_summary(containing, merged)
                        )
                    else:
                        detail = "卷式归一作答分歧：" + "；".join(
                            f"{e['name']}: {answer or '空'}"
                            for e, answer in decided
                        )
                    if ambiguous:
                        detail += "；该解释下读数仍可分歧：" + "/".join(ambiguous)
                    status, option = "flagged", None

            if decision and status in ("flagged", "blank"):
                # A human conclusion is only meaningful where the automatic
                # verdict could not be trusted (disagreement / unprinted).
                # Once a correction makes the cell consistent, recalculated
                # statistics win and the stale conclusion stops applying.
                res = decision["resolution"]
                if res == "skip":
                    status, option, detail = "skipped", None, (
                        "人工核对：跳过（不计入）" +
                        (f"；{decision['note']}" if decision.get("note") else "")
                    )
                elif res == "blank":
                    status, option, detail = "blank", None, (
                        "人工核对：漏答" +
                        (f"；{decision['note']}" if decision.get("note") else "")
                    )
                elif res.startswith("opt:") and res[4:] in stat["options"]:
                    chosen = res[4:]
                    status, option, detail = "counted", chosen, (
                        "人工核对：" + chosen +
                        (f"；{decision['note']}" if decision.get("note") else "")
                    )

            if status == "skipped":
                continue
            if status == "counted":
                stat["counted"] += 1
                stat["options"][option] += 1
            elif status == "blank":
                stat["blank"] += 1
            else:
                stat["flagged"] += 1
                result.flagged.append(
                    {"card_no": card_no, "std_code": code, "detail": detail}
                )
            result.card_results.append(
                {"card_no": card_no, "std_code": code, "status": status,
                 "std_option": option, "detail": detail}
            )

    result.flagged.sort(key=lambda x: (_natural_key(x["card_no"]), _natural_key(x["std_code"])))
    return result


def _cell_reading_summary(explanations, merged) -> str:
    """Human-readable per-form value for the differing cells."""
    parts = []
    for e in explanations:
        form = e["form"]
        per_form = []
        for q_no, cell in merged.items():
            if not cell["differs"]:
                continue
            picks = _cell_picks(form, q_no, cell)
            answers = {row_std_option(form, q_no, r) for r in picks}
            value = next(iter(answers)) if len(answers) == 1 else "分歧"
            per_form.append(f"题{q_no}={value or '空'}")
        parts.append(f"{e['name']}（{'，'.join(per_form)}）")
    return "；".join(parts)


# --------------------------------------------------------------------------
# DB loading + persistence
# --------------------------------------------------------------------------

def load_forms(conn):
    rows = conn.execute(
        "SELECT f.id, f.name, m.q_no, m.letter, m.std_code, m.std_option "
        "FROM forms f JOIN form_mappings m ON m.form_id = f.id "
        "ORDER BY f.id, m.q_no, m.letter"
    ).fetchall()
    return build_forms(
        [(r["id"], r["name"], r["q_no"], r["letter"], r["std_code"], r["std_option"])
         for r in rows]
    )


def load_card_rows(conn):
    """First-scan rows, keyed by card."""
    return load_first_scan(conn)


def load_decisions(conn):
    return {
        (r["card_no"], r["std_code"]): {
            "resolution": r["resolution"], "note": r["note"],
        }
        for r in conn.execute("SELECT card_no, std_code, resolution, note FROM review_decisions")
    }


def compute(conn) -> Analysis:
    return analyse(
        load_forms(conn), load_card_rows(conn), load_decisions(conn),
        load_rescan_scan(conn),
    )


def persist_run(conn, analysis: Analysis, created_at: str) -> int:
    """Insert a full snapshot and return its run id. Caller owns the transaction."""
    cur = conn.execute(
        "INSERT INTO runs(created_at, summary_json) VALUES (?, '{}')", (created_at,)
    )
    run_id = cur.lastrowid
    conn.execute(
        "UPDATE runs SET summary_json = ? WHERE id = ?",
        (json.dumps(analysis.summary(), ensure_ascii=False), run_id),
    )
    conn.executemany(
        "INSERT INTO run_question_stats(run_id, std_code, counted, blank, flagged) "
        "VALUES (?, ?, ?, ?, ?)",
        [(run_id, code, st["counted"], st["blank"], st["flagged"])
         for code, st in analysis.stats.items()],
    )
    conn.executemany(
        "INSERT INTO run_option_counts(run_id, std_code, std_option, cnt) VALUES (?, ?, ?, ?)",
        [(run_id, code, opt, cnt)
         for code, st in analysis.stats.items() for opt, cnt in st["options"].items()],
    )
    conn.executemany(
        "INSERT INTO run_card_results(run_id, card_no, std_code, status, std_option, detail) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        [(run_id, r["card_no"], r["std_code"], r["status"], r["std_option"], r["detail"])
         for r in analysis.card_results],
    )
    conn.executemany(
        "INSERT INTO run_unmatched(run_id, card_no, detail) VALUES (?, ?, ?)",
        [(run_id, u["card_no"], u["detail"]) for u in analysis.unmatched_cards],
    )
    for card_no, explanations in analysis.explanations.items():
        conn.executemany(
            "INSERT INTO run_card_explanations"
            "(run_id, card_no, seq, form_names, usable, detail) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            [(run_id, card_no, e["seq"], e["form_names"], e["usable"], e["detail"])
             for e in explanations],
        )
    conn.executemany(
        "INSERT INTO run_card_discrepancies"
        "(run_id, card_no, q_no, std_code, first_letter, first_code, "
        " second_letter, second_code, first_usable, second_usable, explanation, "
        " detail) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        [(run_id, d["card_no"], d["q_no"], d["std_code"],
          d["first_letter"], d["first_code"], d["second_letter"], d["second_code"],
          int(d["first_usable"]), int(d["second_usable"]),
          json.dumps(sorted({i for xs in d["usable_in"].values() for i in xs})),
          d["detail"])
         for d in analysis.discrepancies],
    )
    return run_id


def prune_runs(conn, keep: int = 4) -> None:
    rows = conn.execute(
        "SELECT id FROM runs ORDER BY id DESC LIMIT -1 OFFSET ?", (keep,)
    ).fetchall()
    for r in rows:
        conn.execute("DELETE FROM runs WHERE id = ?", (r["id"],))
