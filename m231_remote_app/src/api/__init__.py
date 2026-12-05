"""Clientes da API remota usados pelo aplicativo móvel."""

from .client import Pairing, RemoteApi, RemoteApiError, parse_pairing_uri

__all__ = ["Pairing", "RemoteApi", "RemoteApiError", "parse_pairing_uri"]
