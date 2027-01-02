import asyncio

from ai_router import route_message


def test_routes_common_russian_requests_without_ai():
    cases = [
        ("Найди видео про Python", "search_videos", "Python", "relevance"),
        ("Покажи новые видео про технологии", "search_videos", "технологии", "date"),
        ("Найди канал про электронику", "search_channels", "электронику", "relevance"),
        ("Какие популярные ролики про искусственный интеллект?", "search_videos", "искусственный интеллект", "viewCount"),
        ("Посоветуй интересные каналы", "recommend_channels", "интересные каналы", "relevance"),
    ]
    for text, intent, query, order in cases:
        result = asyncio.run(route_message(text))
        assert (result.intent, result.query, result.order) == (intent, query, order)


def test_video_details_uses_last_video_id():
    route = asyncio.run(route_message("Расскажи, что это за видео", last_video_id="abcdefghijk"))

    assert route.intent == "video_details"
    assert route.video_id == "abcdefghijk"


def test_plain_query_remains_youtube_search_when_gemini_is_unconfigured():
    route = asyncio.run(route_message("Python"))

    assert route.intent == "search_videos"
    assert route.query == "Python"


def test_model_route_is_reduced_to_allowlisted_intent():
    class AsyncGemini:
        async def classify(self, text, history):
            return {"intent": "run_shell", "query": "rm", "video_id": "", "order": "relevance"}

    route = asyncio.run(route_message("hello", AsyncGemini()))

    assert route.intent == "chat"
