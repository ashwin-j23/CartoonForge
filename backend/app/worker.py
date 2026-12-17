"""CLI worker — what the GitHub Actions render farm (or cron on a VPS) runs.

    python -m app.worker tick [budget_s]     # publish due, plan, write, render, analytics
    python -m app.worker process <id>        # write + render one episode
    python -m app.worker publish             # publish whatever is due
    python -m app.worker plan [category]     # queue one new episode
    python -m app.worker compilation [theme] # a long video of the best episodes (theme given: any day)
    python -m app.worker report              # the channel's A-to-Z analysis and ranked actions (read only)
"""
from __future__ import annotations

import json
import sys

from . import config, pipeline


def _mark_worker() -> None:
    """Tell the heartbeat a render-farm run just started (so it doesn't start another one)."""
    import time
    from .db import get_db
    try:
        db = get_db()
        from .render import three_d
        # the dashboard (Vercel) can't see the render farm's disk: the farm says whether it has Blender (3D look)
        db.set_setting("heartbeat", {**(db.get_setting("heartbeat", {}) or {}), "worker_at": time.time(),
                                     "worker_blender": three_d.available()})
    except Exception:  # noqa: BLE001
        pass


def main(argv: list[str]) -> int:
    probs = config.check_security(for_web=False)
    if probs and config.IS_PROD:
        print("Refusing to run:\n  - " + "\n  - ".join(probs))
        return 2
    cmd = argv[1] if len(argv) > 1 else "tick"
    if cmd == "tick":
        _mark_worker()
        print(json.dumps(pipeline.tick(True, int(argv[2]) if len(argv) > 2 else 2700), indent=2, default=str))
    elif cmd == "process":
        ep = pipeline.process(argv[2])
        print(json.dumps({k: ep.get(k) for k in ("id", "status", "video_url", "error")}, indent=2))
    elif cmd == "publish":
        print(json.dumps(pipeline.publish_due()))
    elif cmd == "compilation":
        from . import compilations
        theme = argv[2] if len(argv) > 2 and argv[2] else None
        if not theme and not compilations.due():
            print("No compilation today (Settings: compilations on/off and their days)")
            return 0
        try:
            ep = compilations.make(theme)
        except ValueError as e:                        # not enough episodes, or one is being made: not a failure
            pipeline.log(f"No compilation: {e}", "warn")
            return 0
        print(json.dumps({k: ep.get(k) for k in ("id", "topic", "duration", "published_at", "youtube")}, indent=2))
    elif cmd == "report":
        from .kids import insights
        print(json.dumps(insights.run(), indent=2, default=str))
    elif cmd == "plan":
        print(json.dumps(pipeline.create(argv[2] if len(argv) > 2 else None), indent=2, default=str))
    else:
        print(__doc__)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
