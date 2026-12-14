import json

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

import app.legacy_api as main
import app.services as services
from app.config import Settings
from app.database import get_db
from app.models import Base
from app.retrieval import build_retriever


@pytest.fixture
def chat_client(monkeypatch):
    engine = create_engine('sqlite://', connect_args={'check_same_thread': False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    session_factory = sessionmaker(bind=engine)

    def override_db():
        with session_factory() as session:
            yield session

    monkeypatch.setattr(main, 'init_db', lambda: None)
    monkeypatch.setitem(main.app.dependency_overrides, get_db, override_db)
    with TestClient(main.app) as client:
        yield client
    engine.dispose()


@pytest.mark.parametrize(
    ('scenario', 'provider', 'api_key', 'expected_provider'),
    [
        ('success', 'kimi', 'test-kimi-key', 'kimi'),
        ('redacted-question', 'kimi', 'test-kimi-key', 'kimi'),
        ('timeout', 'kimi', 'test-kimi-key', 'mock'),
        ('rate-limit', 'kimi', 'test-kimi-key', 'mock'),
        ('empty-answer', 'kimi', 'test-kimi-key', 'mock'),
        ('missing-key', 'kimi', None, 'mock'),
        ('blank-key', 'kimi', '  ', 'mock'),
        ('explicit-mock', 'mock', 'test-kimi-key', 'mock'),
        ('success', 'hunyuan', None, 'hunyuan'),
    ],
)
def test_chat_api_reports_actual_model(chat_client, monkeypatch, scenario, provider, api_key, expected_provider):
    settings = Settings(
        llm_provider=provider,
        kimi_api_key=api_key,
        kimi_base_url='https://kimi.example.test/v1/',
        kimi_model='kimi-k3',
        kimi_timeout_seconds=1.5,
        hunyuan_api_key='test-hunyuan-key',
        hunyuan_base_url='https://hunyuan.example.test/v1/',
        hunyuan_model='test-hunyuan-model',
        hunyuan_timeout_seconds=1.5,
        retriever_backend='simple',
    )
    retriever = build_retriever(settings.retriever_backend, settings.knowledge_path, settings.chroma_path)
    monkeypatch.setattr(services, 'get_settings', lambda: settings)
    monkeypatch.setattr(services, 'get_retriever', lambda: retriever)
    agent = services.get_agent.__wrapped__()
    monkeypatch.setattr(services, 'get_agent', lambda: agent)
    monkeypatch.setattr(main, 'get_agent', lambda: agent)
    monkeypatch.setattr(main, 'get_agent_graph', services.get_agent_graph.__wrapped__)

    outbound = []
    model_answer = '在 Authorization 请求头中使用 Bearer API Key。'

    def fake_post(url, *, headers, json, timeout):
        outbound.append((url, headers, json, timeout))
        request = httpx.Request('POST', url)
        if scenario == 'timeout':
            raise httpx.ReadTimeout('simulated timeout', request=request)
        if scenario == 'rate-limit':
            return httpx.Response(429, request=request)
        return httpx.Response(
            200,
            json={
                'choices': [{'message': {
                    'content': '  ' if scenario == 'empty-answer' else model_answer,
                    'reasoning_content': '不应出现在接口回答中的推理内容',
                }}],
                'usage': {'prompt_tokens': 20, 'completion_tokens': 10, 'total_tokens': 30},
            },
            request=request,
        )

    monkeypatch.setattr('app.llm.httpx.post', fake_post)

    question = 'API Key 应该放在哪里？'
    synthetic_email = 'demo.user@example.test'
    if scenario == 'redacted-question':
        question += f' 我的邮箱是 {synthetic_email}。'

    response = chat_client.post(
        '/api/v1/chat',
        json={'session_id': f'{provider}-test-{scenario}', 'message': question},
    )

    assert response.status_code == 200
    body = response.json()
    assert body['model_provider'] == expected_provider
    citation_title = '日志脱敏与数据安全' if scenario == 'redacted-question' else 'API 鉴权与 401 错误处理'
    assert body['citations'][0]['title'] == citation_title
    provider_key = f'test-{provider}-key'
    assert provider_key not in response.text
    assert '不应出现在接口回答中的推理内容' not in response.text
    attempted_model = scenario not in {'missing-key', 'blank-key', 'explicit-mock'}
    if attempted_model:
        assert len(outbound) == 1
        url, headers, payload, timeout = outbound[0]
        assert url == f'https://{provider}.example.test/v1/chat/completions'
        assert headers['Authorization'] == f'Bearer {provider_key}'
        if provider == 'hunyuan':
            assert payload['model'] == 'test-hunyuan-model'
            assert payload['temperature'] == 0.1
            assert 'reasoning_effort' not in payload
        else:
            assert payload['model'] == 'kimi-k3'
            assert payload['reasoning_effort'] == 'low'
            assert payload['max_completion_tokens'] == 1024
            assert 'temperature' not in payload
        assert citation_title in payload['messages'][-1]['content']
        serialized_payload = json.dumps(payload, ensure_ascii=False)
        assert provider_key not in serialized_payload
        if scenario == 'redacted-question':
            assert synthetic_email not in serialized_payload
            assert synthetic_email not in response.text
            assert '***@***.***' in serialized_payload
            assert body['need_human'] is True
            assert body['ticket_id']
        assert timeout == 1.5
    else:
        assert not outbound

    if expected_provider != 'mock':
        assert model_answer in body['answer']
        assert body['usage'] == {'prompt_tokens': 20, 'completion_tokens': 10, 'total_tokens': 30}
    else:
        assert 'Authorization' in body['answer']
        assert body['usage'] == {}
        if attempted_model:
            assert '已切换离线模式' in body['answer']
        elif scenario != 'explicit-mock':
            assert '未配置 KIMI_API_KEY' in body['answer']
