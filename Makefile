PYTHON ?= python3

.PHONY: test deb clean

test:
	GDK_BACKEND=x11 $(PYTHON) -m unittest discover -s tests -v

deb:
	./packaging/build-deb.sh

clean:
	rm -rf build dist __pycache__ tests/__pycache__
