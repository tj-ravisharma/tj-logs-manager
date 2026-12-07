# tj-log-tools
#   make test      run all tests (newest Python found by run-python)
#   make test39    run all tests on Apple's Python 3.9 (oldest supported)
#   make install   install / update ~/.log_bucket_sorter, commands and watcher
#   make bundle    build dist/LogSorter-Installer.zip from the last commit
#   make version   write VERSION from git

PY      := $(shell bash src/run-python --which)
VERSION_STR = $(shell git describe --tags --always --dirty 2>/dev/null || echo unknown)

.PHONY: test test39 install bundle version clean

test:
	$(PY) -m unittest discover -s tests -t . -v

test39:
	/usr/bin/python3 -m unittest discover -s tests -t .

version:
	@echo "$(VERSION_STR)" > VERSION
	@echo "version $(VERSION_STR)"

install: version
	bash install.sh

# Built from HEAD (committed files only), so the zip always matches a commit.
bundle: version
	@if [ -n "$$(git status --porcelain)" ]; then \
	  echo "⚠  Uncommitted changes are NOT in the bundle (it is built from HEAD)."; fi
	@rm -rf dist/stage && mkdir -p dist/stage
	git archive --format=tar --prefix=LogSorter-Installer/ HEAD | tar -x -C dist/stage
	@git describe --tags --always 2>/dev/null > dist/stage/LogSorter-Installer/VERSION
	@rm -f dist/LogSorter-Installer.zip
	cd dist/stage && zip -rqX ../LogSorter-Installer.zip LogSorter-Installer
	@rm -rf dist/stage
	@echo "✔ dist/LogSorter-Installer.zip ($$(cat VERSION))"

clean:
	rm -rf dist VERSION src/python_path src/watcher.log
