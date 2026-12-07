"""Исключения ВК-клиента."""


class VKError(Exception):
    """Ошибка API ВК. code — error_code из ответа (0, если ошибка не от API)."""

    def __init__(self, message: str, code: int = 0):
        super().__init__(message)
        self.code = code


class VKAuthError(VKError):
    """Токен недействителен/просрочен или не имеет прав (коды 5, 15, 27, 1051...)."""


class VKCaptchaError(VKError):
    """ВК требует капчу (код 14). Автоматически не решается — нужно вмешательство человека."""

    def __init__(self, message: str, captcha_sid: str = "", captcha_img: str = ""):
        super().__init__(message, 14)
        self.captcha_sid = captcha_sid
        self.captcha_img = captcha_img


class VKRateLimitError(VKError):
    """Слишком часто (коды 6, 9, 29) — не прошло даже после ретраев."""


class VKLimitError(VKError):
    """Исчерпан лимит отложенных записей группы (код 214 или локальная проверка)."""
