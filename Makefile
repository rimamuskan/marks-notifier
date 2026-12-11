.PHONY: install run-web run-worker test demo clean

install:
	python3 -m pip install -r requirements.txt

run-web:
	python3 -m app.web

run-worker:
	python3 -m app.worker

test:
	python3 -m pytest

demo:
	bash scripts/demo.sh

clean:
	rm -rf data .pytest_cache
