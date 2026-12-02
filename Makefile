PYTHON ?= python3
PYTHONPATH ?= src

.PHONY: test check install

test:
	PYTHONPATH=$(PYTHONPATH) $(PYTHON) -m unittest discover -s tests -p 'test_*.py' -v

check:
	PYTHONPATH=$(PYTHONPATH) $(PYTHON) -m hotclone check

install:
	./install.sh
