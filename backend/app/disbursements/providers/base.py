import requests


class ProviderError(Exception):
    pass


def request_json(method, url, **kwargs):
    try:
        response = requests.request(method, url, timeout=(5, 15), allow_redirects=False, **kwargs)
        if not response.ok or 300 <= response.status_code < 400:
            raise ProviderError(f"Provider returned HTTP {response.status_code}.")
        payload = response.json()
        if not isinstance(payload, dict):
            raise ProviderError("Invalid provider response.")
        return payload
    except (requests.RequestException, ValueError) as exc:
        raise ProviderError("Unable to verify the provider response.") from exc
