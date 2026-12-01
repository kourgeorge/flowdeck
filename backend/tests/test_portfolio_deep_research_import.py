def test_portfolio_deep_research_graph_imports():
    # Regression: graph.py once imported langchain.agents.create_agent (langchain 1.x only),
    # but the locked env has langchain 0.3.x.
    from ai_engine.portfolio_deep_research import graph

    assert callable(graph.create_react_agent)
