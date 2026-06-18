from langgraph.graph import END, StateGraph

from tableflows.extraction.sqlbot_core.config import InternalPipelineConfig
from tableflows.extraction.sqlbot_core.finish import build_final_output
from tableflows.extraction.sqlbot_core.nodes import (
    execute_sql_node,
    generate_sql_node,
    planning_node,
    should_execute,
    should_retry,
    validate_sql_node,
)
from tableflows.extraction.sqlbot_core.retrieval import build_retrieval_context
from tableflows.extraction.sqlbot_core.routing import route_query
from tableflows.extraction.sqlbot_core.state import InternalAgentState


def build_graph(config: InternalPipelineConfig):
    graph = StateGraph(InternalAgentState)

    def _routing(state):
        return {"routing_decision": route_query(state)}

    def _retrieval(state):
        return {"retrieval_context": build_retrieval_context(state)}

    def _planning(state):
        return planning_node(state, config)

    def _generate(state):
        return generate_sql_node(state, config)

    def _validate(state):
        return validate_sql_node(state, config)

    def _execute(state):
        return execute_sql_node(state, config)

    def _finish(state):
        return build_final_output(state)

    graph.add_node("routing", _routing)
    graph.add_node("retrieve_knowledge", _retrieval)
    graph.add_node("planning", _planning)
    graph.add_node("generate_sql", _generate)
    graph.add_node("validate_sql", _validate)
    graph.add_node("execute_sql", _execute)
    graph.add_node("finish", _finish)

    graph.set_entry_point("routing")
    graph.add_edge("routing", "retrieve_knowledge")
    graph.add_edge("retrieve_knowledge", "planning")
    graph.add_edge("planning", "generate_sql")
    graph.add_edge("generate_sql", "validate_sql")
    graph.add_conditional_edges(
        "validate_sql",
        should_execute,
        {
            "retry": "generate_sql",
            "execute": "execute_sql",
        },
    )
    graph.add_conditional_edges(
        "execute_sql",
        should_retry,
        {
            "retry": "generate_sql",
            "finish": "finish",
            "error": END,
        },
    )
    graph.add_edge("finish", END)

    return graph.compile()
