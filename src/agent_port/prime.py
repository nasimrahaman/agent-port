"""Serve the bundled skill without contacting a daemon or a provider."""

from pathlib import Path

from .common import PortError

SKILL_DIR = Path(__file__).resolve().with_name("skills") / "agent-port"
TOPICS = (
    "commands",
    "session-lifecycle",
    "orchestration-patterns",
    "output-schemas",
    "troubleshooting",
)


def guide(topic=None, *, mcp=False):
    if topic is not None and topic not in TOPICS:
        raise PortError(f"Unknown topic. Choose from {', '.join(TOPICS)}")
    path = SKILL_DIR / ("SKILL.md" if topic is None else f"references/{topic}.md")
    try:
        text = path.read_text(encoding="utf-8").strip()
    except OSError as exc:
        raise PortError(f"Cannot read agent-port guide: {exc}") from exc
    if topic is None:
        # Replace the skill's relative links with calls usable outside the checkout.
        text = text.split("\n---\n", 1)[-1].lstrip()
        for name in TOPICS:
            call = f'prime(topic="{name}")' if mcp else f"agp prime {name}"
            text = text.replace(f"[{name}](references/{name}.md)", f"`{call}`")
    return text
