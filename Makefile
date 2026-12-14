.DEFAULT_GOAL := demo
.PHONY: install demo test legacy-api legacy-ui evaluate

install:
	python -m pip install -r requirements.txt

demo:
	python -m app

test:
	python -m pytest --ignore=tests/test_day3_intake_ui.py
	python -m pytest tests/test_day3_intake_ui.py

legacy-api:
	python -m uvicorn app.legacy_api:app --reload

legacy-ui:
	python -m streamlit run ui/streamlit_app.py

evaluate:
	python scripts/run_evaluation.py
