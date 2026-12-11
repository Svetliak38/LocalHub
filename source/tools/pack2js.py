"""pack2js.py — собирает пилотные уроки из coursepack.json в ui/courses.pilot.js.

Зачем: приложение читает курсы из ui/courses.js, а пакет — отдельный JSON.
Конвертер не меняет приложение: он добавляет курсы к window.COURSES.

    python tools/pack2js.py --pack ..\\LocalHub-Edu\\coursepack.example.json --out ui/courses.pilot.js
"""
import argparse
import json
from pathlib import Path


def to_lesson(src: dict) -> dict:
    practice = [
        {"id": p.get("id", ""), "level": p.get("level", ""), "task": p.get("task", ""), "done": p.get("done", "")}
        for p in src.get("practice", [])
    ]
    checks = []
    for ch in src.get("check", []):
        points = [str(x).strip() for x in (ch.get("checklist") or []) if str(x).strip()]
        answer = "\n".join("• " + x for x in points)
        hint = ch.get("hint") or ""
        if hint:
            answer = (answer + "\n\n" if answer else "") + "Подсказка: " + hint
        checks.append({"q": ch.get("criterion", ""), "a": answer or "сверьтесь с эталоном",
                       "task_ref": ch.get("task_ref"), "hint": ch.get("hint") or ""})
    return {
        "id": src["id"],
        "title": src["title"],
        "minutes": src.get("minutes", 0),
        "level": src.get("level", 1),
        "goal": src.get("goal", ""),
        "why": src.get("why", ""),
        "terms": src.get("terms", []),
        "theory": src.get("theory", []),
        "practice": practice,
        "check": checks,
        "mistakes": src.get("mistakes", []),
        "llm": src.get("llm") or {},
        "next": src.get("next", ""),
    }


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--pack", required=True)
    ap.add_argument("--out", required=True)
    args = ap.parse_args()

    pack = json.loads(Path(args.pack).read_text(encoding="utf-8"))
    courses = [
        {
            "id": "pilot-" + c["id"],
            "title": c["title"],
            "about": c.get("about", ""),
            "lessons": [to_lesson(lesson) for lesson in c.get("lessons", [])],
        }
        for c in pack.get("courses", [])
    ]
    body = json.dumps(courses, ensure_ascii=False, indent=2)
    text = "// Сгенерировано tools/pack2js.py из coursepack.json. Руками не править.\n"
    text += "window.COURSES = (window.COURSES || []).concat(" + body + ");\n"
    Path(args.out).write_text(text, encoding="utf-8")
    total = sum(len(c["lessons"]) for c in courses)
    print(f"готово: {args.out}; курсов {len(courses)}, уроков {total}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
