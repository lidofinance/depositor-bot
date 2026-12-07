import logging

from prometheus_client import Histogram

from blockchain.beacon_state.constants import FAR_FUTURE_EPOCH
from providers.http_provider import HTTPProvider, NotOkResponse, data_is_dict

logger = logging.getLogger(__name__)

CL_REQUESTS_DURATION = Histogram(
    'cl_requests_duration_seconds',
    'CL API request duration',
    ['endpoint', 'code', 'domain'],
)


class ConsensusClientError(NotOkResponse):
    pass


class ConsensusClient(HTTPProvider):
    """Beacon API client for top-up proof construction."""

    PROVIDER_EXCEPTION = ConsensusClientError
    PROMETHEUS_HISTOGRAM = CL_REQUESTS_DURATION

    API_GET_BLOCK_DETAILS = 'eth/v2/beacon/blocks/{}'
    API_GET_BLOCK_HEADER = 'eth/v1/beacon/headers/{}'
    API_GET_STATE = 'eth/v2/debug/beacon/states/{}'
    API_GET_SPEC = 'eth/v1/config/spec'

    def get_block_details(self, block_id: str) -> dict:
        """
        GET /eth/v2/beacon/blocks/{block_id}
        Returns block message with slot, proposer_index.
        """
        data, _ = self._get(
            self.API_GET_BLOCK_DETAILS,
            path_params=(block_id,),
            retval_validator=data_is_dict,
        )
        return data['message']

    def get_block_header(self, block_id: str) -> dict:
        """
        GET /eth/v1/beacon/headers/{block_id}
        Returns full header with parent_root, state_root, body_root.
        """
        data, _ = self._get(
            self.API_GET_BLOCK_HEADER,
            path_params=(block_id,),
            retval_validator=data_is_dict,
        )
        return data['header']['message']

    def get_gloas_fork_epoch(self) -> int:
        """
        GET /eth/v1/config/spec
        Returns GLOAS_FORK_EPOCH, or FAR_FUTURE_EPOCH if the client does not know the fork yet.
        """
        data, _ = self._get(
            self.API_GET_SPEC,
            retval_validator=data_is_dict,
        )
        return int(data.get('GLOAS_FORK_EPOCH', FAR_FUTURE_EPOCH))

    def get_genesis_fork_version(self) -> bytes:
        """
        GET /eth/v1/config/spec
        Returns GENESIS_FORK_VERSION: deposit signatures are verified in a domain built from it.
        """
        data, _ = self._get(
            self.API_GET_SPEC,
            retval_validator=data_is_dict,
        )
        return bytes.fromhex(data['GENESIS_FORK_VERSION'].removeprefix('0x'))

    def get_beacon_state_ssz(self, state_id: str | int) -> bytes:
        """
        GET /eth/v2/debug/beacon/states/{slot} with Accept: application/octet-stream
        Returns raw SSZ bytes.
        """
        # SSZ request bypasses _get because it needs custom Accept header and raw bytes
        errors = []
        for host_index, host in enumerate(self.hosts):
            try:
                url = self._urljoin(host, self.API_GET_STATE.format(state_id))
                response = self.session.get(
                    url,
                    headers={'Accept': 'application/octet-stream'},
                    timeout=self.request_timeout,
                )
                if response.status_code != 200:
                    raise ConsensusClientError(
                        f'SSZ request failed [{response.status_code}]',
                        status=response.status_code,
                        text=response.text,
                    )
                logger.info(
                    {
                        'msg': 'Fetched beacon state SSZ.',
                        'state_id': state_id,
                        'size_bytes': len(response.content),
                    }
                )
                return response.content
            except Exception as e:
                errors.append(e)
                logger.warning({'msg': f'SSZ fetch failed from CL_API_URLS[{host_index}].', 'error': str(e)})

        raise errors[-1]

    def _get_chain_id_with_provider(self, provider_index: int) -> int:
        data, _ = self._get_without_fallbacks(
            self.hosts[provider_index],
            self.API_GET_SPEC,
            retval_validator=data_is_dict,
        )
        return int(data['DEPOSIT_CHAIN_ID'])
