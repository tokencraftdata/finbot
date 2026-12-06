"""Draw the whole architecture as an Excalidraw file: docs/diagrams/finbot-service.excalidraw.

    python docs/diagrams/make_excalidraw.py [preview.svg]

Open the file at https://excalidraw.com (Open, or drag it in) to view or edit it. The optional
argument also writes a plain SVG of the same layout, for checking it without Excalidraw.
"""
from __future__ import annotations

import json
import os
import sys
from html import escape

HERE = os.path.dirname(os.path.abspath(__file__))
INK = "#1e1e1e"
FILL = {"people": "#e7f5ff", "edge": "#d0ebff", "bot": "#ebfbee", "agent": "#f3f0ff", "shared": "#fff4e6",
        "infra": "#f1f3f5", "idea": "#fff3bf", "gap": "#ffe3e3", "step": "#ffffff", "frame": "transparent"}
STROKE = {"idea": "#e67700", "gap": "#c92a2a"}


class Drawing:
    def __init__(self) -> None:
        self.items: list[dict] = []

    def _add(self, kind: str, x: float, y: float, w: float, h: float, **more: object) -> dict:
        n = len(self.items) + 1
        el = {"id": f"el{n:03d}", "type": kind, "x": x, "y": y, "width": w, "height": h, "angle": 0,
              "strokeColor": INK, "backgroundColor": "transparent", "fillStyle": "solid", "strokeWidth": 1,
              "strokeStyle": "solid", "roughness": 1, "opacity": 100, "groupIds": [], "frameId": None,
              "roundness": None, "seed": 1000 + n, "version": 1, "versionNonce": 5000 + n, "isDeleted": False,
              "boundElements": None, "updated": 1, "link": None, "locked": False, **more}
        self.items.append(el)
        return el

    def text(self, x: float, y: float, words: str, size: int = 16, color: str = INK) -> None:
        lines = words.split("\n")
        self._add("text", x, y, max(len(line) for line in lines) * size * 0.55, len(lines) * size * 1.25,
                  strokeColor=color, text=words, originalText=words, fontSize=size, fontFamily=2,
                  textAlign="left", verticalAlign="top", containerId=None, lineHeight=1.25, baseline=size)

    def box(self, x: float, y: float, w: float, h: float, kind: str, title: str = "", lines: tuple[str, ...] = (),
            size: int = 14, dashed: bool = False) -> None:
        self._add("rectangle", x, y, w, h, backgroundColor=FILL[kind], strokeColor=STROKE.get(kind, INK),
                  strokeWidth=2 if kind in STROKE else 1, strokeStyle="dashed" if dashed else "solid",
                  roundness={"type": 3})
        top = y + 10
        if title:
            self.text(x + 12, top, title, size + 3)
            top += (size + 3) * 1.25 + 6
        if lines:
            self.text(x + 12, top, "\n".join(lines), size, "#343a40")

    def arrow(self, x1: float, y1: float, x2: float, y2: float, label: str = "") -> None:
        self._add("arrow", x1, y1, abs(x2 - x1), abs(y2 - y1), points=[[0, 0], [x2 - x1, y2 - y1]],
                  roundness={"type": 2}, startBinding=None, endBinding=None, startArrowhead=None,
                  endArrowhead="arrow", lastCommittedPoint=None)
        if label:
            self.text((x1 + x2) / 2 + 8, (y1 + y2) / 2 - 10, label, 13, "#495057")

    def excalidraw(self) -> str:
        return json.dumps({"type": "excalidraw", "version": 2, "source": "finbot docs/diagrams/make_excalidraw.py",
                           "elements": self.items,
                           "appState": {"viewBackgroundColor": "#ffffff", "gridSize": None}, "files": {}}, indent=1)

    def svg(self) -> str:
        w = max(e["x"] + e["width"] for e in self.items) + 40
        h = max(e["y"] + e["height"] for e in self.items) + 40
        out = [f'<svg xmlns="http://www.w3.org/2000/svg" width="{w:.0f}" height="{h:.0f}" font-family="Helvetica">',
               '<defs><marker id="a" markerWidth="10" markerHeight="8" refX="9" refY="4" orient="auto">'
               '<path d="M0,0 L10,4 L0,8" fill="none" stroke="#1e1e1e"/></marker></defs>',
               f'<rect width="{w:.0f}" height="{h:.0f}" fill="#fff"/>']
        for e in self.items:
            if e["type"] == "rectangle":
                dash = ' stroke-dasharray="8 6"' if e["strokeStyle"] == "dashed" else ""
                fill = "none" if e["backgroundColor"] == "transparent" else e["backgroundColor"]
                out.append(f'<rect x="{e["x"]}" y="{e["y"]}" width="{e["width"]}" height="{e["height"]}" rx="8" '
                           f'fill="{fill}" stroke="{e["strokeColor"]}" stroke-width="{e["strokeWidth"]}"{dash}/>')
            elif e["type"] == "arrow":
                (_, _), (dx, dy) = e["points"]
                out.append(f'<line x1="{e["x"]}" y1="{e["y"]}" x2="{e["x"] + dx}" y2="{e["y"] + dy}" '
                           'stroke="#1e1e1e" marker-end="url(#a)"/>')
            else:
                for i, line in enumerate(e["text"].split("\n")):
                    out.append(f'<text x="{e["x"]}" y="{e["y"] + e["fontSize"] * (1 + 1.25 * i)}" '
                               f'font-size="{e["fontSize"]}" fill="{e["strokeColor"]}">{escape(line)}</text>')
        return "\n".join(out) + "\n</svg>\n"


def architecture() -> Drawing:
    d = Drawing()
    d.text(60, 28, "finbot as a service: the model writes, code decides", 32)
    d.text(60, 74, "One idea under every part: the model may word an answer or ask for a tool; "
                   "what is true, what is allowed and what changes is decided by code and by people.", 15, "#495057")

    # who uses it
    d.box(60, 120, 320, 84, "people", "Customer or merchant", ("asks about their own records",))
    d.box(900, 120, 320, 84, "people", "Security analyst", ("asks an agent a team has built",))
    d.box(1320, 120, 320, 84, "people", "Reviewer at the ticket desk", ("approves or rejects; never their own",))

    # the way in
    d.box(60, 262, 700, 96, "edge", "Support API   finbot/http_api.py",
          ("load balancer and firewall, signed tokens, rate limits, input screened and masked",
           "in the reference deployment"))
    d.box(900, 262, 740, 96, "edge", "Agent API   finbot/agent_service.py",
          ("list agents, start a session, send a message, hand off; a resend is safe",
           "store calls run in the caller's tenant scope; built and tested, not yet deployed"), dashed=True)
    d.arrow(220, 204, 220, 262)
    d.arrow(1060, 204, 1060, 262)

    # the support bot's turn
    d.box(60, 420, 700, 372, "bot", "Support bot: one turn   finbot/orchestrator.py")
    steps = [("1  Clarify", ("ask until one", "record is", "confirmed; never", "the top guess")),
             ("2  Read", ("tools read", "records and", "policies only;", "tenant set by code")),
             ("3  Write", ("the model words", "the answer;", "failover chain,", "circuit breaker")),
             ("4  Check", ("each claim", "against its", "record, field", "and role")),
             ("5  Answer", ("the answer, a", "repair, the", "record as code", "states it, or no"))]
    for i, (title, lines) in enumerate(steps):
        x = 78 + i * 134
        d.box(x, 468, 124, 134, "step", title, lines, 13)
        if i:
            d.arrow(x - 10, 535, x, 535)
    d.box(78, 622, 664, 152, "idea", "The paper's core idea: evidence-grounded answers", (
        "The assistant is read-only. It confirms which record is meant before it answers.",
        "Every claim keeps its record and its financial role (amount, status, reason,",
        "policy) and is traced to a field of what the tools returned. A claim that does",
        "not hold is repaired, replaced by the record or the cited policy, or refused."))
    d.arrow(410, 358, 410, 420)

    # the agent platform
    d.box(900, 420, 740, 372, "agent", "Agent platform: any team's agent   finbot/agentkit.py")
    cells = [("Agent kit", ("a spec: tools, schemas,", "scopes per role, limits;", "unsafe specs refused")),
             ("Identity and grants", ("the person as verified in", "this request; a signed grant",
                                      "per round: tenant, session,", "agent, scopes; 5 minutes")),
             ("Tools", ("in process, sandboxed,", "or a tool pod that holds", "only the public key")),
             ("Agent to agent", ("hand off, or ask (read", "only); the current token's", "scopes; 4 agents at most;",
                                 "answer screened")),
             ("Write once", ("one journal place per write", "in a message; a rerun never", "repeats or adds a change,",
                             "even after a pod dies")),
             ("Approval", ("a ticket: exact change,", "another person, expires,", "one run"))]
    for i, (title, lines) in enumerate(cells):
        d.box(918 + (i % 3) * 240, 464 + (i // 3) * 122, 228, 112, "step", title, lines, 13)
    d.box(918, 710, 708, 78, "idea", "The paper's rule for agents: the answer check", (
        "Ids, numbers, dates, money, links and value words must be in this turn's tool results. One rewrite,",
        "then code states the records. A sentence that names a record is held to that record.",), 13)
    d.arrow(1270, 358, 1270, 420)
    d.arrow(1480, 204, 1480, 262)

    # what both share
    d.text(60, 826, "Shared by both", 17)
    shared = [("Session store", ("DynamoDB: lease, journal,", "compare-and-swap commit,", "sealed per tenant")),
              ("Queue and workers", ("SQS; workers hold no", "state; a turn is saved", "only when complete")),
              ("Tickets", ("requests and approvals;", "only people resolve", "them")),
              ("Events and audit", ("one security event", "stream; audit log is", "hash chained")),
              ("Keys", ("KMS: grant signing,", "encryption per tenant;", "no secrets in pods")),
              ("Adaptive guardrails", ("rules from reviewed", "mistakes: shadow,", "canary, then active"))]
    for i, (title, lines) in enumerate(shared):
        d.box(60 + i * 266, 856, 250, 112, "shared", title, lines, 13)
    d.arrow(410, 792, 410, 852)
    d.arrow(1270, 792, 1270, 852)

    d.box(60, 1020, 1580, 84, "infra", "Kubernetes on AWS, defined in code   deploy/k8s, infra/cdk", (
        "default-deny network, no route to the internet, private endpoints only, read-only containers, "
        "tool pods with no cloud role and no way out",))
    d.arrow(850, 968, 850, 1020)
    d.text(60, 1124, "Checked offline with a scripted model and synthetic data. Not deployed, and not yet run "
                     "against a live model. A dashed border means built but not deployed.", 14, "#495057")
    return d


def main() -> None:
    d = architecture()
    with open(os.path.join(HERE, "finbot-service.excalidraw"), "w") as f:
        f.write(d.excalidraw() + "\n")
    if len(sys.argv) > 1:
        with open(sys.argv[1], "w") as f:
            f.write(d.svg())


if __name__ == "__main__":
    main()
