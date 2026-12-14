"""Сопоставление и правила. На входе только данные зафиксированного выпуска."""
import hashlib
import json
from dataclasses import asdict, dataclass
from typing import Protocol


def canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def digest(value):
    return hashlib.sha256(canonical(value).encode("utf-8")).hexdigest()


@dataclass
class Comparison:
    common: list[str]
    missing: list[str]
    extra: list[str]
    unspecified: list[str]


def compare_actions(frame, description):
    if description is None or frame["status"] == "unclear":
        return None
    perceived, expected = set(frame["actions"]), set(description["actions"])
    only_visual = sorted(perceived - expected)
    return Comparison(sorted(perceived & expected), sorted(expected - perceived),
                      only_visual if description["complete"] else [],
                      [] if description["complete"] else only_visual)


@dataclass
class Facts:
    frame: dict
    description: dict | None
    comparison: Comparison | None
    thresholds: dict


@dataclass
class Decision:
    state: str
    reason: str
    evidence: dict
    advice: str | None = None


class Rule(Protocol):
    code: str

    def evaluate(self, facts: Facts) -> Decision: ...


class AttentionRule:
    code = "R-01"

    def evaluate(self, facts: Facts) -> Decision:
        desc, frame = facts.description, facts.frame
        group = frame["group"]
        threshold = facts.thresholds.get(group)
        evidence = {"group": group, "threshold": threshold, "attention": frame["attention"]}
        if desc is None:
            return Decision("неприменимо", "Описание не связано с рамкой.", evidence)
        evidence["important"] = desc["important"]
        if desc["important"] is None or threshold is None:
            return Decision("неприменимо", "Не заданы значимость или порог для группы.", evidence)
        if desc["important"] and frame["attention"] < threshold:
            return Decision("сработало", "Доля внимания к значимому элементу ниже порога группы.",
                            evidence, "Проверить контраст и положение элемента в контексте задачи.")
        return Decision("без замечания", "Условие низкого внимания к значимому элементу не выполнено.", evidence)


class AffordanceRule:
    code = "R-02"

    def __init__(self, no_issue_reason="По указанным в описании действиям расхождений с прогнозом не выявлено. "
                                     "Фактическое поведение по данным описания: {behavior}.",
                 behavior_label="Фактическое поведение по данным описания"):
        self.no_issue_reason = no_issue_reason
        self.behavior_label = behavior_label

    def evaluate(self, facts: Facts) -> Decision:
        desc, comparison = facts.description, facts.comparison
        evidence = {"prediction_status": facts.frame["status"], "scores": facts.frame["scores"]}
        if desc is None:
            return Decision("неприменимо", "Описание не связано с рамкой.", evidence)
        evidence.update(source=desc["source"], behavior=desc["behavior"], complete=desc["complete"])
        if comparison is None:
            return Decision("неприменимо", "Модель указала неопределённый набор действий (unclear).", evidence)
        evidence.update(asdict(comparison))
        if comparison.missing or comparison.extra:
            reason = f'Расхождение с описанием. Источник: {desc["source"]}. {self.behavior_label}: {desc["behavior"]}.'
            return Decision("сработало", reason, evidence,
                            "Проверить, какие действия подсказывает внешний вид элемента.")
        return Decision("без замечания", self.no_issue_reason.format(behavior=desc["behavior"]), evidence)


class RuleBook:
    def __init__(self, rules: tuple[Rule, ...]):
        self.rules = rules

    def report(self, header, frames, descriptions, bindings, thresholds, revision):
        descriptions_by_id = {item["id"]: item for item in descriptions}
        pairs = sorted(bindings, key=lambda pair: (pair["description_id"], pair["frame_id"]))
        checks, advice, comparisons = [], [], []
        for frame in frames:
            matched = [descriptions_by_id[p["description_id"]] for p in pairs if p["frame_id"] == frame["id"]]
            for description in matched or [None]:
                description_id = description["id"] if description else None
                comparison = compare_actions(frame, description)
                if comparison is not None:
                    comparisons.append({"frame_id": frame["id"], "description_id": description_id,
                                        **asdict(comparison), "source": description["source"],
                                        "complete": description["complete"], "behavior": description["behavior"]})
                facts = Facts(frame, description, comparison, thresholds)
                for rule in self.rules:
                    result = rule.evaluate(facts)
                    key = [rule.code, frame["id"], description_id]
                    checks.append({"rule": rule.code, "frame_id": frame["id"], "description_id": description_id,
                                   "state": result.state, "reason": result.reason, "evidence": result.evidence})
                    if result.advice is not None:
                        advice.append({"id": digest(key), "rule": rule.code, "frame_id": frame["id"],
                                       "description_id": description_id, "reason": result.reason, "text": result.advice})
        params = {"interface_type": header["interface_type"], "descriptions": descriptions, "bindings": pairs}
        return {**header, **params, "revision": revision, "frames": frames, "comparisons": comparisons,
                "checks": checks, "recommendations": advice, "parameters_sha256": digest(params)}


DEMO_RULE_VERSION = "demo-rules-2"
RULEBOOKS = {
    "demo-rules-1": RuleBook((AttentionRule(), AffordanceRule("Подтверждённое описание не даёт основания для замечания.", "Поведение"))),
    DEMO_RULE_VERSION: RuleBook((AttentionRule(), AffordanceRule())),
}
