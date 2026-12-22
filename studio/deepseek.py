"""One explicit second opinion. No project, filesystem or tool access."""
import http.client
import json
import re
import threading

MODEL = 'deepseek-flash'
_lock = threading.Lock()


def review(key, text, confirmed=False):
    if confirmed is not True:
        raise ValueError('Подтвердите отправку текста в DeepSeek.')
    if not isinstance(text, str) or not text.strip() or len(text) > 4000:
        raise ValueError('Для проверки нужен текст до 4000 символов.')
    if not key:
        raise ValueError('Для DeepSeek задайте DEEPSEEK_API_KEY при запуске PMAP.')
    if key in text or re.search(r'(?i)sk-[a-z0-9_-]{16,}|-----BEGIN [^\n]*PRIVATE KEY|(?:password|token|api[_-]?key)\s*[:=]', text):
        raise ValueError('В тексте возможны секреты. Удалите их перед отправкой.')
    if not _lock.acquire(blocking=False):
        raise ValueError('Дождитесь окончания предыдущей проверки DeepSeek.')
    try:
        return _request(text, key)
    finally:
        _lock.release()


def _request(text, key):
    connection = http.client.HTTPSConnection('api.deepseek.com', timeout=60)
    data = {'model': MODEL, 'max_tokens': 800, 'stream': False, 'thinking': {'type': 'disabled'},
            'messages': [{'role': 'user', 'content': text}]}
    try:
        connection.request('POST', '/chat/completions', json.dumps(data).encode(),
                           {'Content-Type': 'application/json', 'Authorization': 'Bearer ' + key})
        response = connection.getresponse()
        if response.status != 200:
            raise ValueError(f'DeepSeek вернул HTTP {response.status}. Автоповтор отключён.')
        try:
            result = json.loads(response.read(256001))
            choice = result['choices'][0]
            answer = choice['message']['content']
            if choice.get('finish_reason') != 'stop' or not isinstance(answer, str) or not answer.strip():
                raise ValueError
        except (ValueError, KeyError, TypeError, IndexError, AttributeError) as exc:
            raise ValueError('DeepSeek не вернул полный ответ. Проверьте запрос.') from exc
        usage = result.get('usage')
        tokens = usage.get('total_tokens') if isinstance(usage, dict) else None
        return {'model': MODEL, 'answer': answer.replace(key, '[скрыто]'),
                'tokens': tokens if type(tokens) is int and tokens >= 0 else None}
    except (OSError, http.client.HTTPException, UnicodeError) as exc:
        raise ValueError('Нет ответа от DeepSeek. Запрос мог быть оплачен. Автоповтор отключён.') from exc
    finally:
        connection.close()
