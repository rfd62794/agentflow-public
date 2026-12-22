# Context for the reviewer

Follow-up to the review-clone directive: a ref such as `--upload-pack=...` or an account
such as `--hostname=evil` must never be parsed by git or gh as an option. The change
must refuse option-shaped values and terminate option parsing where a positional
follows; it must not change any other behaviour, and the repo style is PEP 8.
