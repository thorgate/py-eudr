from __future__ import annotations

import contextvars
import typing as t
from contextlib import contextmanager

from zeep import Client as ZeepClient
from zeep import Plugin
from zeep.settings import Settings
from zeep.transports import Transport

from py_eudr.exceptions import EUDRError
from py_eudr.transport import WellFormedResponseTransport, make_transport
from py_eudr.username_token import EUDRUsernameToken

ACCEPTANCE_HOST = "acceptance.eudr.webcloud.ec.europa.eu"
PRODUCTION_HOST = "eudr.webcloud.ec.europa.eu"


def service_address(service_name: str, *, test: bool) -> str:
    """Return the SOAP endpoint address of an EUDR service."""
    host = ACCEPTANCE_HOST if test else PRODUCTION_HOST
    return f"https://{host}/tracesnt/ws/{service_name}"


def default_settings() -> Settings:
    """zeep settings used by default: tolerate unknown elements in responses, so an
    optional element added by the server does not break every call."""
    return Settings(strict=False)


CREDENTIALS_HINT = (
    "pass the credentials per request with "
    "`with client.authenticated(username=..., authentication_key=...):` "
    "(a client is shared by all threads, so credentials stored on it could be sent "
    "with another user's requests)"
)


def authenticate_not_supported() -> t.NoReturn:
    """Raise the error of the removed ``authenticate()`` methods."""
    raise EUDRError(f"authenticate() is not supported: {CREDENTIALS_HINT}")


class _RequireAuthentication(Plugin):
    """Refuse to send a request without WS-Security credentials."""

    def __init__(self, client: ServiceClient) -> None:
        self.client = client

    def egress(self, envelope, http_headers, operation, binding_options):
        if self.client.wsse is None:
            raise EUDRError(
                "Client is not authenticated: make the call inside "
                "`with client.authenticated(...)` (its credentials are not visible in "
                "threads that do not copy the context)"
            )
        return envelope, http_headers


class ServiceClient(ZeepClient):
    """Zeep client of a single EUDR web service.

    WSDL and XSD files are loaded from the schemas vendored in the package (no
    network access), and the service is bound to the acceptance (``test=True``) or
    production endpoint regardless of the ``soap:address`` in the WSDL.

    Pass ``vendored_schemas=False`` to load the definitions from the live server
    instead, e.g. to debug a schema drift. A ``transport`` given explicitly is used
    as is: a plain :class:`zeep.transports.Transport` loads the definitions from the
    network; use :func:`py_eudr.transport.make_transport` to configure the vendored one.

    Credentials are only passed per request with :meth:`authenticated`, which keeps
    them in the current context (thread or asyncio task), so one instance can serve
    requests for different users concurrently. Nothing is stored on the instance:
    :meth:`authenticate`, assigning ``wsse`` and :meth:`set_default_soapheaders` raise
    :class:`py_eudr.exceptions.EUDRError`, and so do calls without credentials,
    including :meth:`create_message`.
    """

    service_name: str = ""

    def __init__(
        self,
        service_name: t.Optional[str] = None,
        *,
        test: bool = True,
        vendored_schemas: bool = True,
        transport: t.Optional[Transport] = None,
        settings: t.Optional[Settings] = None,
        plugins: t.Sequence[Plugin] = (),
    ):
        if service_name is not None:
            self.service_name = service_name
        if not self.service_name:
            raise ValueError("service_name is required")
        self._test = test
        # Credentials only live in these context variables, set inside authenticated()
        # (never on construction or on the instance).
        self._wsse_context: contextvars.ContextVar[t.Optional[EUDRUsernameToken]] = (
            contextvars.ContextVar(f"eudr_wsse_{id(self)}", default=None)
        )
        self._soapheaders_context: contextvars.ContextVar[
            t.Optional[t.Dict[str, str]]
        ] = contextvars.ContextVar(f"eudr_soapheaders_{id(self)}", default=None)
        settings = settings or default_settings()
        if transport is None:
            transport = make_transport(vendored_schemas=vendored_schemas)
        if isinstance(transport, WellFormedResponseTransport):
            transport.xml_huge_tree = settings.xml_huge_tree
        super().__init__(
            f"{self.address}?wsdl",
            transport=transport,
            settings=settings,
            plugins=[_RequireAuthentication(self), *plugins],
        )

        # The vendored WSDL points at acceptance; always bind to the selected environment.
        (service,) = self.wsdl.services.values()
        (port,) = service.ports.values()
        self._bound_service = self.create_service(port.binding.name, self.address)

    @property
    def service(self):
        """The service proxy bound to the acceptance or production address."""
        return self._bound_service

    def bind(
        self,
        service_name: t.Optional[str] = None,
        port_name: t.Optional[str] = None,
    ):
        """Like :meth:`zeep.Client.bind`, but bound to the selected environment's
        address instead of the ``soap:address`` of the vendored WSDL."""
        services = self.wsdl.services
        service = (
            services[service_name] if service_name else next(iter(services.values()))
        )
        port = (
            service.ports[port_name]
            if port_name
            else next(iter(service.ports.values()))
        )
        return self.create_service(port.binding.name, self.address)

    @property
    def test(self) -> bool:
        return self._test

    @property
    def address(self) -> str:
        return service_address(self.service_name, test=self.test)

    def get_client_id(self, client_id: t.Optional[str]):
        if client_id is not None:
            return client_id

        if self.test:
            return "eudr-test"

        return "eudr-repository"

    def authenticate(
        self,
        *,
        username: str,
        authentication_key: str,
        client_id: t.Optional[str] = None,
    ) -> t.NoReturn:
        """Not supported: always raises :class:`py_eudr.exceptions.EUDRError`.

        Credentials stored on a shared client would be used by every thread, so a
        request could be sent with another user's credentials. Use
        ``with client.authenticated(...)`` instead.
        """
        authenticate_not_supported()

    @contextmanager
    def authenticated(
        self,
        *,
        username: str,
        authentication_key: str,
        client_id: t.Optional[str] = None,
    ) -> t.Iterator[ServiceClient]:
        """Use the given credentials for the calls inside the ``with`` block.

        They apply to the current context (thread or asyncio task) only and are removed
        when the block ends, also on an exception. Code run in another thread sees them
        only when the context is copied (``asyncio.to_thread`` and
        ``contextvars.copy_context().run`` do, ``loop.run_in_executor`` and plain
        threads do not); without them its calls raise
        :class:`py_eudr.exceptions.EUDRError`.

        Do not ``yield`` (or ``await`` in an async generator) inside the block: while
        the generator is paused, its credentials stay in the context of the code
        that runs it. Blocks that end out of order (e.g. such a generator closed
        inside another block) clear the credentials of the context and raise
        :class:`py_eudr.exceptions.EUDRError`.
        """
        wsse = EUDRUsernameToken(username, authentication_key)
        soapheaders = {"webServiceClientId": self.get_client_id(client_id)}
        wsse_token = self._wsse_context.set(wsse)
        header_token = self._soapheaders_context.set(soapheaders)
        try:
            yield self
        finally:
            if (
                self._wsse_context.get() is wsse
                and self._soapheaders_context.get() is soapheaders
            ):
                self._wsse_context.reset(wsse_token)
                self._soapheaders_context.reset(header_token)
            else:
                # Another block was entered after this one and is still open, or
                # was ended out of order: resetting would restore credentials that
                # are no longer valid here (another user's, in the worst case).
                self._wsse_context.set(None)
                self._soapheaders_context.set(None)
                raise EUDRError(
                    "authenticated() blocks exited out of order (a block left open "
                    "in a paused generator?): the credentials of this context are "
                    "cleared"
                )

    # zeep reads `wsse` and `_default_soapheaders` on every call. Its constructor assigns
    # None to both; any other assignment would store credentials on the shared instance.

    @property
    def wsse(self):
        return self._wsse_context.get()

    @wsse.setter
    def wsse(self, value):
        if value is not None:
            raise EUDRError(f"Assigning wsse is not supported: {CREDENTIALS_HINT}")

    @property
    def _default_soapheaders(self):
        return self._soapheaders_context.get()

    @_default_soapheaders.setter
    def _default_soapheaders(self, value):
        if value is not None:
            raise EUDRError(
                f"set_default_soapheaders() is not supported: {CREDENTIALS_HINT}"
            )


class EchoClient(ServiceClient):
    service_name = "EudrEchoService"


class DueDiligenceStatementClientV3(ServiceClient):
    service_name = "EUDRDueDiligenceStatementServiceV3"


class SimplifiedDeclarationClientV3(ServiceClient):
    service_name = "EUDRSimplifiedDeclarationServiceV3"


class VerifyDeclarationClientV3(ServiceClient):
    service_name = "EUDRVerifyDeclarationServiceV3"


class DueDiligenceStatementClientV4(ServiceClient):
    service_name = "EUDRDueDiligenceStatementServiceV4"


class SimplifiedDeclarationClientV4(ServiceClient):
    service_name = "EUDRSimplifiedDeclarationServiceV4"


class VerifyDeclarationClientV4(ServiceClient):
    service_name = "EUDRVerifyDeclarationServiceV4"
