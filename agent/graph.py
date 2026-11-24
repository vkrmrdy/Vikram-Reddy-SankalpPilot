from typing import TypedDict

from agent.llm import get_model
from agent.prompts import QUESTION_PROMPT, SYSTEM_PROMPT


class AgentState(TypedDict, total=False):
    question: str
    answer: str


def answer_node(state: AgentState) -> AgentState:
    model = get_model()
    messages = [
        {"role": "system", "content": SYSTEM_PROMPT},
        {"role": "user", "content": QUESTION_PROMPT.format(question=state["question"])},
    ]
    return {"answer": model.invoke(messages)}


class AgentGraph:
    def invoke(self, state: AgentState) -> AgentState:
        return answer_node(state)


def create_graph() -> AgentGraph:
    return AgentGraph()
