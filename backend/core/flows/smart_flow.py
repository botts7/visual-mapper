"""
Navigation steps of a generated Smart Flow.

They come from the learned navigation graph and run unattended, so only steps
that can be checked while they run are used: taps that name their element, and
Back. Each one stores the screen it starts on and the screen it opens, and the
flow stops if either is wrong (see learned_path.py).
"""

from typing import Any, Dict, List, Optional

from .learned_path import can_replay, same_activity, tap_spec

_SETTLE_MS = 1500  # For values that load after the screen has opened


def can_generate(graph, transition) -> bool:
    return transition.action.action_type in ("tap", "go_back") and can_replay(
        graph, transition
    )


def find_path(navigation_manager, package: str, source_id: str, target_id: str):
    """Cheapest path made only of steps that can be generated, or None."""
    graph = navigation_manager.get_graph(package)
    return graph and navigation_manager.find_path(
        package, source_id, target_id, usable=lambda t: can_generate(graph, t)
    )


def is_outdated(graph, screen_id: str) -> bool:
    """
    True for a screen known by its activity only, if there is a better one.

    Teaching an app again leaves these behind.
    """
    screen = graph.screens[screen_id]
    return not screen.ui_landmarks and any(
        other.ui_landmarks
        and same_activity(other.activity, screen.activity, graph.package)
        for other in graph.screens.values()
    )


def needs_restart(graph, home_id: str) -> bool:
    """
    True if launching the app may leave it on another screen than its home.

    A launch only checks the activity, so it can't tell tabs apart. The last run
    may have ended on one of them.
    """
    home = graph.screens[home_id]
    return any(
        screen_id != home_id
        and same_activity(screen.activity, home.activity, graph.package)
        and not is_outdated(graph, screen_id)
        for screen_id, screen in graph.screens.items()
    )


def screen_name(screen) -> str:
    return screen.activity.split(".")[-1] if screen.activity else screen.screen_id[:8]


def _label(spec: Dict[str, Any]) -> Optional[str]:
    return spec.get("text") or spec.get("content_desc") or spec.get("resource_id")


def navigation_steps(graph, path) -> List[Dict[str, Any]]:
    steps = []
    for transition in path.transitions:
        source = graph.screens[transition.source_screen_id]
        target = graph.screens[transition.target_screen_id]
        name = screen_name(target)
        step = {
            "step_type": transition.action.action_type,
            "description": f"Go back to {name}",
            "expected_screen_id": source.screen_id,
            "target_screen_id": target.screen_id,
            "screen_activity": source.activity,
            "screen_package": graph.package,
            "validate_state": False,  # Checked by the step itself
        }
        if step["step_type"] == "tap":
            spec = {k: v for k, v in tap_spec(transition.action).items() if v}
            step["description"] = f'Tap "{_label(spec)}" to open {name}'
            step["strict"] = True
            step["element"] = spec
        steps.append(step)
        steps.append(
            {
                "step_type": "wait",
                "duration": _SETTLE_MS,
                "description": f"Wait for {name}",
                "screen_activity": target.activity,
                "validate_state": False,
            }
        )
    return steps
