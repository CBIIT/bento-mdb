"""caDSR authentication tests without live Prefect or caDSR access."""

from unittest.mock import Mock, call, patch

import pytest
import requests
from prefect.blocks.system import Secret

from bento_mdb.clients import CADSRClient


@pytest.fixture
def secret_load():
    with patch("bento_mdb.clients.Secret.load") as load:
        load.side_effect = [Secret(value="test-user"), Secret(value="123456")]
        yield load


def test_both_endpoints_use_cached_basic_auth(secret_load):
    client = CADSRClient()
    secret_load.assert_not_called()
    response = Mock(status_code=200)
    response.json.return_value = {"DataElement": {"longName": "Example"}}
    with patch("bento_mdb.clients.requests.get", return_value=response) as get:
        client.fetch_cde_details("123", "1")
        client.fetch_cde_valueset_info("123", "1")
    assert get.call_count == 2
    for request in get.call_args_list:
        assert request.kwargs["auth"] == ("test-user", "123456")
        assert request.args[0].endswith("/123?version=1")
    assert secret_load.call_args_list == [call("cadsr-username"), call("cadsr-password")]


def test_missing_block_prevents_unauthenticated_request(secret_load):
    secret_load.side_effect = ValueError("Block not found")
    with patch("bento_mdb.clients.requests.get") as get:
        with pytest.raises(ValueError, match="Block not found"):
            CADSRClient().fetch_cde_details("123")
    get.assert_not_called()


@pytest.mark.parametrize("status_code", [401, 403])
def test_valueset_auth_failure_propagates(secret_load, status_code):
    response = requests.Response()
    response.status_code = status_code
    with patch("bento_mdb.clients.requests.get", return_value=response):
        with pytest.raises(requests.HTTPError) as error:
            CADSRClient().fetch_cde_valueset_info("123", "1")
    assert error.value.response.status_code == status_code
