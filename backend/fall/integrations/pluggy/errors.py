"""Erros internos sanitizados da integração Pluggy."""


class PluggyError(RuntimeError):
    """Erro da integração sem detalhes sensíveis da resposta externa."""


class PluggyConfigurationError(PluggyError):
    """Configuração ausente ou inválida para usar a integração."""


class PluggyAuthenticationError(PluggyError):
    """A Pluggy recusou as credenciais ou a API Key."""


class PluggyValidationError(PluggyError):
    """A Pluggy recusou os parâmetros enviados."""


class PluggyConsentExpiredError(PluggyError):
    """O consentimento externo expirou e exige ação do usuário."""


class PluggyResourceNotProvidedError(PluggyError):
    """A instituição não forneceu o recurso solicitado."""


class PluggyTransientError(PluggyError):
    """Falha temporária elegível à política de retry."""

    def __init__(self, retry_after_seconds: float | None = None) -> None:
        super().__init__("Falha temporária ao chamar a Pluggy.")
        self.retry_after_seconds = retry_after_seconds
