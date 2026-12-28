"""Selección de proveedor para LangChain/LangGraph y CrewAI."""
import os
from pathlib import Path
from urllib.parse import urlsplit

from dotenv import load_dotenv


MAX_TOKENS_RAZONA = 16000  # L. tope de salida si el modelo razona: el razonamiento cuenta dentro
MAX_ESPERA_RAZONA = 600    # L. segundos por llamada si razona; un timeout también se cobra
ESFUERZOS = ('low', 'high', 'max')  # los que admite kimi-k3
LOCALES = ('localhost', '127.0.0.1', '::1')  # L. únicos destinos que pueden ir sin cifrar


def url_segura(var, predeterminada):
    """URL del proveedor: https, o http solo hacia este equipo. Por ella viajan tu clave y tus tesis."""
    url = os.getenv(var, predeterminada).strip()
    try:
        partes = urlsplit(url)
        host = partes.hostname
    except ValueError:
        host = None
    if not host or not (partes.scheme == 'https' or (partes.scheme == 'http' and host in LOCALES)):
        raise ValueError(f'{var} debe usar https:// (http:// solo se admite hacia localhost).')
    return url


def causas(e):
    """El error y los que lo originaron: CrewAI envuelve algunos errores del proveedor."""
    vistos = []
    while e is not None and not any(e is v for v in vistos):  # CrewAI hace 'raise e from e'
        vistos.append(e)
        yield e
        e = e.__cause__


def falla_general(e):
    """True si a cualquier otra petición le pasaría lo mismo: clave, permiso, modelo o cupo
    rechazados, o conexión que nunca se abrió."""
    for c in causas(e):
        codigo = getattr(c, 'status_code', None)
        if codigo is not None:
            return codigo in (401, 403, 404, 429)
        if type(c).__name__ in ('ConnectError', 'ConnectTimeout'):  # de httpx
            return True
    return False


def sin_cobro(e):
    """True solo si el proveedor rechazó la petición antes de que el modelo trabajara: una falla
    general o un formato inválido.

    Kimi no documenta si cobra esos rechazos; se supone que no. Ante cualquier otra duda es False y
    la llamada cuenta con su peor caso: Kimi sí cobra los timeouts, y un content_filter (400) puede
    saltar por la respuesta ya generada."""
    return falla_general(e) or any(
        getattr(c, 'status_code', None) == 400 and getattr(c, 'type', None) == 'invalid_request_error'
        for c in causas(e))


def filtrado(e):
    """True si el proveedor bloqueó el contenido: el problema es de ese texto, no del servicio."""
    return any(getattr(c, 'type', None) == 'content_filter' for c in causas(e))


def provider(agent=None):
    """Proveedor efectivo de un agente (o el global si no tiene uno propio)."""
    load_dotenv(Path(__file__).with_name('.env'))
    prefix = f'{agent.upper()}_' if agent else ''
    return os.getenv(prefix + 'LLM_PROVIDER', os.getenv('LLM_PROVIDER', 'ollama')).strip().lower()


def settings(agent=None):
    load_dotenv(Path(__file__).with_name('.env'))
    prefix = f'{agent.upper()}_' if agent else ''
    prov = provider(agent)
    model = os.getenv(prefix + 'MODELO') if agent else None
    if prov == 'ollama':
        return dict(model=model or os.getenv('OLLAMA_MODEL', 'llama3.2:3b'),
                    base_url=url_segura('OLLAMA_BASE_URL', 'http://localhost:11434/v1'),
                    api_key='ollama')
    if prov == 'kimi':
        key = os.getenv('MOONSHOT_API_KEY', '').strip()
        if not key:
            raise ValueError('Configura MOONSHOT_API_KEY en .env para usar Kimi.')
        modelo = model or os.getenv('KIMI_MODEL', 'kimi-k3')
        comun = dict(model=modelo, base_url=url_segura('KIMI_BASE_URL', 'https://api.moonshot.ai/v1'),
                     api_key=key)
        if modelo.startswith('kimi-k3'):  # siempre razona y no admite `thinking`: solo se regula cuánto
            var = prefix + 'KIMI_ESFUERZO' if os.getenv(prefix + 'KIMI_ESFUERZO') else 'KIMI_ESFUERZO'
            esfuerzo = os.getenv(var, 'low').strip().lower()
            if esfuerzo not in ESFUERZOS:
                raise ValueError(f"{var} debe ser {', '.join(ESFUERZOS)}.")
            return dict(comun, reasoning_effort=esfuerzo)
        # Los demás no razonan por defecto: sus tokens cuentan dentro de max_tokens y
        # pueden agotarlo antes de la respuesta. KIMI_THINKING=enabled lo activa.
        var = prefix + 'KIMI_THINKING' if os.getenv(prefix + 'KIMI_THINKING') else 'KIMI_THINKING'
        thinking = os.getenv(var, 'disabled').strip().lower()
        if thinking not in ('disabled', 'enabled'):
            raise ValueError(f'{var} debe ser disabled o enabled.')
        return dict(comun, extra_body={'thinking': {'type': thinking}})
    raise ValueError('LLM_PROVIDER debe ser ollama o kimi.')


def razona(config):
    """True si el modelo de esa configuración (la de settings) gasta tokens en razonar."""
    return ('reasoning_effort' in config
            or config.get('extra_body', {}).get('thinking', {}).get('type') == 'enabled')


def limites_llamada(agent, max_tokens, espera):
    """(tope de salida, segundos) por llamada: los del script, o los ampliados si el modelo razona."""
    return (MAX_TOKENS_RAZONA, MAX_ESPERA_RAZONA) if razona(settings(agent)) else (max_tokens, espera)


def langchain_llm():
    from langchain_openai import ChatOpenAI
    return ChatOpenAI(**settings(), timeout=180, max_retries=0)


def crewai_llm(agent=None, max_tokens=None, timeout=180):
    """LLM para CrewAI. max_tokens y timeout son límites duros por llamada (OWASP LLM10)."""
    from crewai import LLM
    config = settings(agent)
    config['model'] = 'openai/' + config['model']
    return LLM(**config, max_tokens=max_tokens, timeout=timeout, max_retries=0)


if __name__ == '__main__':
    import sys
    prompt = ' '.join(sys.argv[1:]) or 'Responde brevemente en español: ¿estás listo?'
    print(langchain_llm().invoke(prompt).content)