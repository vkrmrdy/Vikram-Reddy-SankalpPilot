from agent.graph import create_graph


def test_graph_answers_question():
    result = create_graph().invoke({"question": "What can I do?"})
    assert "answer" in result
