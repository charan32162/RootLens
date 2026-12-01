"""Optional LangGraph orchestration over the SAME handlers the built-in loop uses. UNVERIFIED.

Why optional: IncidentWorkflow already is an explicit, persisted, bounded state machine. LangGraph adds value only
if you want its checkpointers, streaming, or graph tooling. The nodes below simply call `workflow.advance`, so
safety properties (step budget, policy, approvals) are identical in both orchestrations.
"""

from __future__ import annotations

from collections.abc import Hashable
from typing import Any, TypedDict

from langgraph.graph import END, StateGraph

from rootlens.agent.workflow import IncidentWorkflow, PausedForApproval
from rootlens.enums import IncidentState
from rootlens.models import AgentRun, Incident
from rootlens.state_machine import TERMINAL


class GraphState(TypedDict):
    incident: Incident
    run: AgentRun
    paused: bool


def build_graph(workflow: IncidentWorkflow) -> Any:
    def make_node(state_name: IncidentState):
        def node(gs: GraphState) -> GraphState:
            try:
                return {**gs, "incident": workflow.advance(gs["incident"], gs["run"]), "paused": False}
            except PausedForApproval:
                return {**gs, "paused": True}
        node.__name__ = state_name.value
        return node

    def route(gs: GraphState) -> str:
        inc = gs["incident"]
        return END if gs["paused"] or inc.state in TERMINAL else inc.state.value

    g = StateGraph(GraphState)
    active = [s for s in IncidentState if s not in TERMINAL]
    for s in active:
        g.add_node(s.value, make_node(s))
        targets: dict[Hashable, str] = {t.value: t.value for t in active}
        targets[END] = END
        g.add_conditional_edges(s.value, route, targets)
    g.set_conditional_entry_point(lambda gs: gs["incident"].state.value, {s.value: s.value for s in active})
    return g.compile()
