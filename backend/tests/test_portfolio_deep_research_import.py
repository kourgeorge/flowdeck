def test_portfolio_deep_research_graph_imports():
    # Regression: graph.py imported langchain.agents.create_agent while the lock still
    # had langchain 0.3.x, so the module failed to load. Since T-182 the lock has
    # langchain 1.x, where create_agent is the supported agent builder.
    from ai_engine.portfolio_deep_research import graph

    assert callable(graph.create_agent)
