"""Bearer header shared by authenticated HTTP endpoints."""

from fastapi.security import APIKeyHeader

bearer_header = APIKeyHeader(name='Authorization', scheme_name='BearerToken',
    description='Enter Bearer followed by the API key.', auto_error=False)
