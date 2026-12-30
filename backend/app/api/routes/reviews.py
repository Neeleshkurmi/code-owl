from fastapi import APIRouter

# The old POST /test endpoint ran the model for anyone who called it, with no
# login. Use `python -m eval.run` to try a review without posting it.
router = APIRouter(
    prefix="/api/v1/reviews",
    tags=["reviews"],
)
