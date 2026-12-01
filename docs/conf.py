#!/usr/bin/env python3

# Configuration file for the Sphinx documentation builder.

# -- Path setup --------------------------------------------------------------

import datetime
import importlib.metadata
import os
import sys

# The importable package lives under src/ as targets/, so that directory must be on the
# path for autodoc to import it. This is redundant when the package is pip-installed (how
# CI and Read the Docs build), but it keeps a bare local build working.
sys.path.insert(0, os.path.abspath('../src'))

# -- Project information -----------------------------------------------------

project = 'rms-hst-targets'
# Sphinx requires this variable to be named `copyright`, shadowing the builtin.
copyright = f'{datetime.date.today().year}, SETI Institute'   # noqa: A001
author = 'SETI Institute'

# The full version, including alpha/beta/rc tags
try:
    release = importlib.metadata.version('rms-hst-targets')
except importlib.metadata.PackageNotFoundError:
    release = '0.0.0'  # fallback for an uninstalled working tree

# -- General configuration ---------------------------------------------------

# Add any Sphinx extension module names here, as strings
extensions = [
    'sphinx.ext.autodoc',
    'sphinx.ext.viewcode',
    'sphinx.ext.napoleon',
    'sphinx.ext.intersphinx',
    'sphinxcontrib.mermaid',
    'myst_parser',
]

# Add any paths that contain templates here, relative to this directory.
templates_path = ['_templates']

# List of patterns, relative to source directory, that match files and
# directories to ignore when looking for source files.
# This pattern also affects html_static_path and html_extra_path.
exclude_patterns = ['_build', 'Thumbs.db', '.DS_Store']

# CONTRIBUTING.md is split in contributing.rst; the tail fragment starts at
# "## ..." so MyST reports a false-positive heading-level warning.
suppress_warnings = ['myst.header']

# The suffix(es) of source filenames.
source_suffix = ['.rst', '.md']

# The docstrings wrap variable names in single backticks. Napoleon renders the name of
# each entry in a `Parameters:` block in bold, so the default role must be `strong` for a
# mention of that same name in the surrounding prose to match it. Double backticks mark
# code expressions, and italics mark math symbols that are not variable names, such as
# *x*-axis. An API symbol that should link to its own entry carries an explicit role
# instead.
default_role = 'strong'

# -- Options for HTML output -------------------------------------------------

# The theme to use for HTML and HTML Help pages.
html_theme = 'sphinx_rtd_theme'

# Add any paths that contain custom static files (such as style sheets) here,
# relative to this directory. They are copied after the builtin static files,
# so a file named "default.css" will overwrite the builtin "default.css".
# html_static_path = ['_static']

add_module_names = False
autodoc_typehints_format = "short"

# -- Extension configuration -------------------------------------------------

# Napoleon settings
napoleon_google_docstring = True
napoleon_numpy_docstring = True
napoleon_include_init_with_doc = False
napoleon_include_private_with_doc = False
napoleon_include_special_with_doc = True
napoleon_use_admonition_for_examples = False
napoleon_use_admonition_for_notes = False
napoleon_use_admonition_for_references = False
napoleon_use_ivar = False
napoleon_use_param = True
napoleon_use_rtype = True
napoleon_preprocess_types = False
napoleon_type_aliases = None
napoleon_attr_annotations = True

# Intersphinx settings
intersphinx_mapping = {
    'python': ('https://docs.python.org/3', None),
    'numpy': ('https://numpy.org/doc/stable/', None),
    'matplotlib': ('https://matplotlib.org/stable/', None),
}

# MyST-Parser settings
myst_enable_extensions = [
    "colon_fence",
    "deflist",
]

# Generate anchors for h1-h3 headings so in-page links like [text](#some-heading)
# in the Markdown guides resolve.
myst_heading_anchors = 3

# Mermaid settings — use client-side rendering so no mmdc binary is required
# in CI or on ReadTheDocs.
mermaid_output_format = 'raw'
