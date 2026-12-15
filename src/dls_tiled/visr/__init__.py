"""ViSR plugins: ``spectroscopy`` (2-D binning of spectroscopy scans) and
``tomography`` (live views of tomography scans)."""

from dls_tiled.visr.spectroscopy import spectroscopy_router

# The spectroscopy router's name before the plugins were split, still used by
# deployed configs as ``dls_tiled.visr:visr_router``.
visr_router = spectroscopy_router

__all__ = ["spectroscopy_router", "visr_router"]
