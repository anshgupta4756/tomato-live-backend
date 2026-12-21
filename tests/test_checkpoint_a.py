from fastapi import Query

from app.main import app


@app.get("/test-validation", include_in_schema=False)
async def test_validation(value: int = Query(...)) -> dict[str, int]:
    return {"value": value}


@app.get("/test-error", include_in_schema=False)
async def failing_route() -> dict[str, str]:
    raise RuntimeError("sensitive details")


async def test_health(client):
    response = await client.get("/health")
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


async def test_unknown_route(client):
    response = await client.get("/does-not-exist")
    assert response.status_code == 404
    assert response.json() == {
        "error": {"code": "NOT_FOUND", "message": "Not found", "details": None}
    }


async def test_wrong_method(client):
    response = await client.post("/health")
    assert response.status_code == 405
    assert response.json()["error"]["code"] == "METHOD_NOT_ALLOWED"


async def test_validation_format(client):
    response = await client.get("/test-validation")
    assert response.status_code == 422
    assert isinstance(response.json()["error"]["details"], list)
    assert set(response.json()["error"]["details"][0]) == {"field", "message"}


async def test_unhandled_error(client):
    response = await client.get("/test-error")
    assert response.status_code == 500
    assert response.json() == {
        "error": {"code": "INTERNAL_ERROR", "message": "Internal server error", "details": None}
    }
