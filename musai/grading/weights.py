"""Resolve per-period category weights and the remaining share for Default."""

from collections import Counter
from dataclasses import dataclass, field
from hashlib import sha256
import json

from musai.grading.engine import components_to_json, compute_partial, weighted_categories
from sqlmodel import select

from musai.models import Activity, CourseGradeWeights, GradebookItem

DEFAULT = "default"
UNASSIGNED = "unassigned"
LOCAL = "gradebook"
BUILTIN = {"general": "General", "special": "Special", "exam": "Exam", "forum": "Forum"}
LABELS = {DEFAULT: "Default", UNASSIGNED: "Unassigned", **BUILTIN}
TOTAL = 10_000  # Hundredths of a percentage point.


def settings_for(sess, course_id):
    return sess.get(CourseGradeWeights, course_id) or CourseGradeWeights(course_id=course_id)


def labels_for(settings):
    return {**LABELS, **settings.categories}


def legacy_key(category):
    return "exam" if category == "forum" else category


@dataclass(frozen=True)
class PeriodWeights:
    shares: dict[str, float]
    legacy: bool = False
    items: dict[int, GradebookItem] = field(default_factory=dict)

    def bucket(self, category):
        if category == UNASSIGNED:
            return UNASSIGNED
        if self.legacy or "forum" not in self.shares:
            category = legacy_key(category)
        return category if category in self.shares else DEFAULT

    def bonus(self, activity):
        item = self.items.get(activity.activity_id if hasattr(activity, "activity_id") else activity.id)
        return (item.bonus_points or 0) if item and activity.category != UNASSIGNED else 0

    def earned_bonus(self, results):
        return sum(self.bonus(result) * (result.value_pct or 0) / 100 for result in results)

    def coefficients(self, mapped):
        remaining = Counter(self.shares)
        equal = Counter()
        explicit = {}
        for activity in mapped:
            key = activity.id if isinstance(activity, Activity) else activity.activity_id
            bucket = self.bucket(activity.category)
            item = self.items.get(key)
            if bucket == UNASSIGNED or (self.legacy and bucket == DEFAULT) or self.bonus(activity):
                explicit[key] = 0.0
            elif item and item.weight_pct is not None:
                explicit[key] = item.weight_pct / 100
                remaining[bucket] -= explicit[key]
            else:
                equal[bucket] += 1
        for activity in mapped:
            key = activity.id if isinstance(activity, Activity) else activity.activity_id
            if key not in explicit:
                bucket = self.bucket(activity.category)
                explicit[key] = max(remaining[bucket], 0) / equal[bucket]
        return explicit

    def has_overallocated_category(self, mapped):
        allocated = Counter()
        for activity in mapped:
            item = self.items.get(activity.id)
            bucket = self.bucket(activity.category)
            if item and item.weight_pct is not None and bucket != UNASSIGNED:
                allocated[bucket] += item.weight_pct
        return any(weight > self.shares.get(bucket, 0) * 100 + 1e-7 for bucket, weight in allocated.items())

    def breakdown(self, results, *, binding=None):
        results = [result for result in results if result.category != UNASSIGNED]
        if self.legacy and not self.items:
            total, parts = compute_partial(
                results, self.shares["general"], self.shares["special"], self.shares["exam"]
            )
            averages = {"general": parts.general_avg, "special": parts.special, "exam": parts.exam}
            payload = json.loads(components_to_json(parts))
            if binding:
                payload["weight_binding"] = binding
            return total, averages, json.dumps(payload)
        weighted = [result for result in results if not self.bonus(result)
                    and self.bucket(result.category) in self.shares]
        total, categories = weighted_categories(weighted, self.shares, self.bucket)
        if self.items:
            coefficients = self.coefficients(results)
            total = sum((result.value_pct or 0) * coefficients[result.activity_id]
                        for result in results) if any(coefficients.values()) else None
        payload = {
            "categories": categories, "weight_binding": binding,
        }
        if self.items:
            payload["gradebook_bonus"] = self.earned_bonus(results)
        return total, {key: item["average"] for key, item in categories.items()}, json.dumps(payload)

    def gaps(self, activities) -> tuple[list[str], list]:
        """What makes this period's grades wrong without a warning: the categories that weigh something and have
        no activity (everyone gets 0 for that share), and the activities whose category weighs nothing."""
        filled = self.counts(activities)
        empty = [key for key, share in self.shares.items() if share > 1e-9 and not filled.get(key)]
        idle = [activity for activity in activities if activity.category != UNASSIGNED and not self.bonus(activity)
                and self.shares.get(self.bucket(activity.category), 0) <= 1e-9]
        return empty, idle

    def counts(self, activities):
        return Counter(self.bucket(activity.category) for activity in activities if not self.bonus(activity))

    def binding(self, activities):
        if self.legacy and not self.items and not any(activity.category == UNASSIGNED for activity in activities):
            return None
        inputs = [self.shares, sorted((activity.id, self.bucket(activity.category)) for activity in activities)]
        if self.items:
            inputs.append(sorted((item.activity_id, item.weight_pct, item.bonus_points)
                                 for item in self.items.values()))
        return sha256(json.dumps(inputs, sort_keys=True).encode()).hexdigest()


def matches_computation(grade, binding):
    try:
        saved = json.loads(grade.components_json)
    except (TypeError, ValueError):
        return binding is None
    previous = saved.get("weight_binding") if isinstance(saved, dict) else None
    return previous == binding


def for_period(settings, partial, mapped, sess=None):
    ids = [activity.id for activity in mapped if activity.moodle_modname == LOCAL]
    items = {item.activity_id: item for item in sess.exec(select(GradebookItem).where(
        GradebookItem.activity_id.in_(ids)))} if sess is not None and ids else {}
    if partial is not None:
        configured = settings.periods.get(str(partial.id))
        if configured is not None:
            return PeriodWeights({
                **{key: value / TOTAL for key, value in configured.items()},
                DEFAULT: (TOTAL - sum(configured.values())) / TOTAL,
            }, items=items)
        if any(activity.category in BUILTIN and activity.moodle_modname != LOCAL for activity in mapped):
            return PeriodWeights({
                "general": partial.weight_general,
                "special": partial.weight_special,
                "exam": partial.weight_exam,
            }, legacy=True, items=items)
    return PeriodWeights({DEFAULT: 1.0}, items=items)


def current_binding(sess, partial):
    setup = settings_for(sess, partial.course_id)
    mapped = list(sess.exec(select(Activity).where(Activity.course_id == partial.course_id,
                                                   Activity.partial_id == partial.id)))
    if not mapped and str(partial.id) not in setup.periods:
        return None
    return for_period(setup, partial, mapped, sess).binding(mapped)
