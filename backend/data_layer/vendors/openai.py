from openai import OpenAI
from .config import get_config


def get_global_news_openai(curr_date, look_back_days=7, limit=5, query=None):
    config = get_config()
    client = OpenAI(base_url=config["backend_url"])

    focus = f" Focus the search on: {query.strip()}." if query and query.strip() else ""
    prompt = (
        f"Can you search global or macroeconomics news from {look_back_days} days before {curr_date} to {curr_date} "
        f"that would be informative for trading purposes?{focus} Make sure you only get the data posted during "
        f"that period. Limit the results to {limit} articles."
    )
    response = client.responses.create(
        model=config["quick_think_llm"],
        input=[
            {
                "role": "system",
                "content": [
                    {
                        "type": "input_text",
                        "text": prompt,
                    }
                ],
            }
        ],
        text={"format": {"type": "text"}},
        reasoning={},
        tools=[
            {
                "type": "web_search_preview",
                "user_location": {"type": "approximate"},
                "search_context_size": "low",
            }
        ],
        max_output_tokens=4096,
        store=True,
    )

    return response.output[1].content[0].text
