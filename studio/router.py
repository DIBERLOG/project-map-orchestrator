"""Pure policy for choosing the next Studio action; produces plans, never approvals.

Inputs are a trusted local capabilities snapshot. DeepSeek and Codex availability
are indications, not a successful provider call. The executor must recheck the
policy, installed model/capability and user's consent at the point of use.
"""
import re

from .deepseek import MODEL as DEEPSEEK_MODEL


SPECIALIST_ROLES = ("reader", "dependency", "summary", "classifier", "diff", "test", "memory")
SPECIALIST_KINDS = tuple("specialist_" + role for role in SPECIALIST_ROLES)
_KINDS = ("search", "architecture", "audit", "review", "implement", "plan", "context", "context_semantic", "recommendations", "recommendation_ai", *SPECIALIST_KINDS)
_PROVIDERS = ("deterministic", "qwen", "embedding", "deepseek", "codex")
_TAG = re.compile(r"[a-z0-9][a-z0-9._-]*:[a-z0-9][a-z0-9._-]*")
_QWEN = re.compile(r"qwen[a-z0-9._-]*:[a-z0-9][a-z0-9._-]*")


def _local_tag(value):
    return (type(value) is str and 0 < len(value) <= 160 and "cloud" not in value
            and _TAG.fullmatch(value) is not None)


def _qwen_candidate(value):
    return (_QWEN.fullmatch(value) is not None
            and not any(word in value for word in ("embedding", "reranker")))


def _route(provider, action, state, code, reason, *, model="", calls=0):
    return {"provider": provider, "action": action, "state": state, "code": code,
            "reason": reason, "model": model, "requires_approval": state == "needs_approval",
            "external_calls": calls}


def _candidate(provider, kind, mode, requested, installed, deepseek_ready, codex_ready, budget, embedding_ready):
    if mode == "local" and provider in ("deepseek", "codex"):
        return _route(provider, "none", "blocked", "local_only",
                      "В локальном режиме внешние запросы и передача задачи Codex выключены.")
    if kind == "recommendations":
        if provider == "deterministic":
            return _route(provider,kind,"ready","static_recommendations","Локальные AST-проверки всех допустимых Python-файлов. Без модели, исполнения и внешних запросов.")
        return _route(provider,"none","blocked","static_recommendations_only","Статические проверки не требуют модели.")
    if kind == "recommendation_ai" and provider != "qwen":
        return _route(provider,"none","blocked","recommendation_local_only","ИИ-рекомендации выполняются только локальной Qwen со ссылками на источники.")
    if kind == "context_semantic":
        if provider != "embedding":
            return _route(provider, "none", "blocked", "semantic_local_only", "Семантическое ранжирование выполняется только локальной embeddinggemma.")
        if requested:
            return _route(provider,"none","blocked","embedding_fixed_model","Выберите автоматическую модель: для этого маршрута используется embeddinggemma.")
        if not embedding_ready:
            return _route(provider,"none","unavailable","embedding_unavailable","Локальная embeddinggemma не установлена. Автоподмены нет.")
        return _route(provider,"context_semantic","ready","bounded_rerank","Сначала ограниченный FTS-поиск, затем локальное семантическое ранжирование. Внешних запросов нет.",model="embeddinggemma:latest")
    if provider == "embedding":
        return _route(provider,"none","blocked","embedding_only","Embeddinggemma используется только для семантического ранжирования.")
    if kind == "context":
        if provider == "deterministic":
            return _route(provider, kind, "ready", "bounded_context", "Локальный индексированный поиск, точные ссылки на источники и ограниченный объём контекста.")
        return _route(provider, "none", "blocked", "local_context_only", "Контекст остаётся локальным; внешние маршруты запрещены.")
    if kind in SPECIALIST_KINDS and provider != "qwen":
        return _route(provider, "none", "blocked", "local_specialist_only", "Специализированные роли работают только в локальной очереди Qwen.")
    if kind in ("search", "architecture"):
        if provider == "deterministic":
            return _route(provider, kind, "ready", "deterministic_task",
                          "Поиск работает по тексту; модель и внешний запрос не нужны."
                          if kind == "search" else "Граф строится по Python AST и локальному Tree-sitter, без модели и внешнего запроса.")
        return _route(provider, "none", "blocked", "deterministic_only",
                      "Для этой задачи Studio использует локальный алгоритм без модели.")
    if provider == "deterministic":
        return _route(provider, "none", "blocked", "unsupported_task",
                      "Локальный алгоритм строит граф и ищет фрагменты, но не делает ревью или план.")
    if provider == "qwen":
        if kind not in ("audit", "review", "recommendation_ai", *SPECIALIST_KINDS):
            return _route(provider, "none", "blocked", "unsupported_task",
                          "Qwen здесь проверяет фрагменты кода; она не исполняет задачи и не строит план проекта.")
        if requested and requested not in installed:
            return _route(provider, "none", "unavailable", "model_unavailable",
                          "Выбранный тег Qwen отсутствует среди доступных локальных моделей. Подмены не будет.")
        if not installed:
            return _route(provider, "none", "unavailable", "no_local_qwen",
                          "Нет подходящей локальной Qwen. Облачный провайдер автоматически не подставляется.")
        selected = requested or min(installed, key=lambda n: (
            n != ("qwen3:8b" if kind=="recommendation_ai" else "qwen3:4b-instruct"), "-vl" in n, n))
        if kind == "recommendation_ai":
            return _route(provider,kind,"ready","local_recommendation_anchors","Локальная Qwen предложит изменение, доработку или улучшение только по проверяемым якорям. Рекомендации не применяются автоматически.",model=selected)
        if kind in SPECIALIST_KINDS:
            return _route(provider, kind, "ready", "local_specialist", "Один локальный исполнитель Qwen, ограниченный контекст со ссылками. Без внешнего API и автоподмены.", model=selected)
        return _route(provider, "audit", "ready", "local_qwen",
                      "Локальная Qwen проверит выбранные фрагменты, без отправки кода во внешний сервис.",
                      model=selected)
    if provider == "deepseek":
        if kind not in ("audit", "review"):
            return _route(provider, "none", "blocked", "unsupported_task",
                          "DeepSeek подключён для второго мнения по согласованному тексту, не для выполнения задачи.")
        if budget == 0:
            return _route(provider, "none", "blocked", "external_budget_zero",
                          "Бюджет внешних вызовов равен нулю: отправка в DeepSeek запрещена.")
        if not deepseek_ready:
            return _route(provider, "none", "unavailable", "deepseek_unavailable",
                          "Нет настроенного доступа к DeepSeek. Другой провайдер автоматически не выбирается.")
        return _route(provider, "review", "needs_approval", "confirm_deepseek_text",
                      "Сначала проверьте точный текст. Только после отдельного согласия возможен один внешний запрос.",
                      model=DEEPSEEK_MODEL, calls=1)
    if kind not in ("implement", "plan", "review"):
        return _route(provider, "none", "blocked", "unsupported_task",
                      "Ручная передача Codex предназначена для реализации, планирования и сложного ревью.")
    if not codex_ready:
        return _route(provider, "none", "unavailable", "codex_unavailable",
                      "Ручная передача в Codex недоступна. Studio не запускает другой инструмент вместо него.")
    return _route(provider, "handoff", "needs_approval", "confirm_manual_handoff",
                  "Проверьте текст передачи и сами решите, открывать ли его в Codex. Studio ничего не отправит и не запустит.")


def choose_route(kind, mode, preference, model, models, deepseek_ready, codex_ready, external_calls, embedding_ready=False):
    """Plan a route; external_calls in the input is 0/1 budget, in output planned API calls.

    'model' is only the optional requested local Qwen tag, not a remote credential,
    model name override or shell command. No dynamic capability lookup or fallback.
    """
    if type(kind) is not str or kind not in _KINDS:
        raise ValueError("Недопустимый тип задачи.")
    if type(mode) is not str or mode not in ("local", "hybrid"):
        raise ValueError("Недопустимый режим.")
    if type(preference) is not str or preference not in ("auto", *_PROVIDERS):
        raise ValueError("Недопустимый провайдер.")
    if type(models) is not list or len(models) > 256 or not all(_local_tag(tag) for tag in models):
        raise ValueError("Некорректный список тегов локальных моделей.")
    if type(model) is not str or (model != "" and not (_local_tag(model) and _qwen_candidate(model))):
        raise ValueError("Некорректный тег запрошенной локальной Qwen.")
    if type(deepseek_ready) is not bool or type(codex_ready) is not bool or type(embedding_ready) is not bool:
        raise ValueError("Доступность провайдера должна быть логическим значением.")
    if type(external_calls) is not int or external_calls not in (0, 1):
        raise ValueError("Лимит внешних запросов должен быть 0 или 1.")
    installed = {tag for tag in models if _qwen_candidate(tag)}
    candidates = {p: _candidate(p, kind, mode, model, installed, deepseek_ready, codex_ready,
                                external_calls, embedding_ready) for p in _PROVIDERS}
    if preference != "auto":
        picked = preference
    elif kind == "context_semantic":
        picked = "embedding"
    elif kind in ("search", "architecture", "context", "recommendations"):
        picked = "deterministic"
    elif kind in ("audit", "review", "recommendation_ai", *SPECIALIST_KINDS):
        picked = "qwen"
    else:
        picked = None
    if picked is None:
        code = "manual_choice_required" if mode == "hybrid" else "no_local_executor"
        reason = ("Для реализации или плана выберите Codex вручную и проверьте текст передачи."
                  if mode == "hybrid" else "Локального исполнителя для этой задачи нет. Внешняя передача выключена.")
        top = _route("none", "none", "blocked", code, reason)
    else:
        top = candidates[picked].copy()
        if top["state"] in ("blocked", "unavailable"):
            top["provider"] = "none"
    alternatives = [{k: row[k] for k in ("provider", "action", "state", "code", "reason")}
                    for p, row in candidates.items() if p != picked]
    return {"kind": kind, "mode": mode, "preference": preference, **top, "alternatives": alternatives}
