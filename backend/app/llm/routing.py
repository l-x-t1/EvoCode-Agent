"""First enabled match, with deterministic and auditable task features."""
import re


def route(config, request, file_count):
    kind = ("bugfix" if re.search(r"修复|错误|bug|fix", request, re.I)
            else "docs" if re.search(r"文档|docs?", request, re.I)
            else "testing" if re.search(r"测试|test", request, re.I) else "feature")
    features = {"task_type": kind, "file_count": file_count,
                "complexity": min(1, len(request)/2000 + file_count/100)}
    rules = config.get("rules", []) if isinstance(config, dict) else config
    for rule in rules if isinstance(rules, list) else []:
        if not isinstance(rule, dict) or rule.get("enabled") is not True:
            continue
        cond = rule.get("condition")
        if not isinstance(cond, dict) or rule.get("target") not in ("glm-5.3", "glm-5.3-flash"):
            continue
        feature = features.get(str(cond.get("metric")))
        op, value = cond.get("op"), cond.get("value")
        if ((op == "in" and isinstance(value, list) and feature is not None and feature in value)
                or (type(feature) in (float, int) and type(value) in (float, int)
                    and ((op == "<" and feature < value) or (op == ">" and feature > value)))):
            return rule["target"]
    return "auto"
