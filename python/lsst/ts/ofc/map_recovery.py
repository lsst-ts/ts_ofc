# This file is part of ts_ofc.
#
# Developed for the Vera C. Rubin Observatory Telescope and Site Systems.
# This product includes software developed by the LSST Project
# (https://www.lsst.org).
# See the COPYRIGHT file at the top-level directory of this distribution
# for details of code ownership.
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE. See the
# GNU General Public License for more details.
#
# You should have received a copy of the GNU General Public License
# along with this program. If not, see <https://www.gnu.org/licenses/>.

"""Maximum a posteriori (MAP) optical-state recovery.

The state ``d`` of one visit minimizes

    (w - S d)^T (s^2 N)^-1 (w - S d) + d^T P^-1 d,

with ``w`` the measured wavefront, ``S`` the sensitivity, ``N`` the
measurement noise covariance (including turbulence jitter), ``s^2`` a
per-visit noise scale and ``P = diag(prior_sigma^2)`` a zero-mean Gaussian
prior. Whitening the data by ``N`` and the state by ``P`` turns this into
``y = A x + n`` with unit noise and unit prior; with ``A = U Sigma V^T`` each
mode's amplitude is the unconstrained one times the Wiener gain
``Sigma_i^2 / (Sigma_i^2 + s^2)``. The solve is linear, so it has a single
minimum and cannot pile values up the way a barrier does.
"""

__all__ = ["MapResult", "invert_map", "noise_scale_from_differences"]

from dataclasses import dataclass

import numpy as np
from scipy.linalg import cho_factor, solve_triangular
from scipy.stats import chi2


@dataclass
class MapResult:
    """MAP states and their posterior, one entry per visit.

    Attributes
    ----------
    dof : `np.ndarray`
        Posterior mean, ``(n_visits, n_dof)``, physical DOF units.
    cov : `np.ndarray`
        Posterior covariance, ``(n_visits, n_dof, n_dof)``, physical DOF units
        squared.
    resolution : `np.ndarray`
        ``(n_visits, n_dof, n_dof)``, dimensionless in the sense that
        ``E[dof] = resolution @ true_dof``. Its diagonal is the fraction of
        each DOF set by the data (1) rather than by the prior (0).
    gain : `np.ndarray`
        Wiener gain of each whitened mode, ``(n_visits, n_dof)``, descending
        order of the whitened singular values; dimensionless.
    chi2 : `np.ndarray`
        ``r^T N^-1 r`` of the residual ``r = w - S dof``, ``(n_visits,)``,
        with the unscaled ``N``; dimensionless.
    n_terms : `np.ndarray`
        Finite wavefront terms used per visit, ``(n_visits,)``.
    noise_scale : `np.ndarray`
        The ``s^2`` used per visit, ``(n_visits,)``; dimensionless.
    """

    dof: np.ndarray
    cov: np.ndarray
    resolution: np.ndarray
    gain: np.ndarray
    chi2: np.ndarray
    n_terms: np.ndarray
    noise_scale: np.ndarray

    @property
    def n_eff(self) -> np.ndarray:
        """Number of modes the data set, ``sum(gain)``, per visit."""
        return self.gain.sum(axis=1)

    def residual_dof(self) -> np.ndarray:
        """Return the expected ``chi2 / noise_scale``, ``n_terms - sum(gain)``.

        Exact when the states follow the prior and the noise follows
        ``noise_scale * N``; the divisor for rescaling ``N`` from residuals.
        """
        return self.n_terms - self.n_eff


def _whitened_svd(forward, chol, prior_sigma):
    """SVD of ``L^-1 S diag(prior_sigma)``, with the full right basis."""
    a = solve_triangular(chol, forward, lower=True) * prior_sigma[None, :]
    u, sigma, vh = np.linalg.svd(a, full_matrices=True)
    n_dof = forward.shape[1]
    sig = np.zeros(n_dof)
    sig[: len(sigma)] = sigma
    return u[:, : len(sigma)], sigma, sig, vh.T


def invert_map(
    wavefront: np.ndarray,
    forward: np.ndarray,
    noise_covariance: np.ndarray,
    prior_sigma: np.ndarray,
    noise_scale: float | np.ndarray = 1.0,
) -> MapResult:
    """MAP optical state of each visit.

    Parameters
    ----------
    wavefront : `np.ndarray`
        ``(n_visits, n_terms)`` or ``(n_terms,)``, um of wavefront. Non-finite
        entries are left out of that visit's fit (its noise covariance is
        marginalized, not zero-filled).
    forward : `np.ndarray`
        Sensitivity, ``(n_terms, n_dof)``, um of wavefront per physical DOF
        unit.
    noise_covariance : `np.ndarray`
        ``N``, ``(n_terms, n_terms)``, um**2 of wavefront, positive definite,
        in the row order of `forward`.
    prior_sigma : `np.ndarray`
        Prior width per DOF, ``(n_dof,)``, physical DOF units. The prior mean
        is zero: the wavefront is measured from the current state, so the
        recovered DOF are a change from it.
    noise_scale : `float` or `np.ndarray`, optional
        ``s^2`` multiplying ``N``, one value or one per visit; dimensionless.

    Returns
    -------
    result : `MapResult`
    """
    wavefront = np.atleast_2d(np.asarray(wavefront, dtype=float))
    forward = np.asarray(forward, dtype=float)
    noise_covariance = np.asarray(noise_covariance, dtype=float)
    prior_sigma = np.asarray(prior_sigma, dtype=float)
    n_visits, n_terms = wavefront.shape
    n_dof = forward.shape[1]
    if forward.shape[0] != n_terms or noise_covariance.shape != (n_terms, n_terms):
        raise ValueError(
            f"shapes disagree: wavefront {wavefront.shape}, forward {forward.shape}, "
            f"noise_covariance {noise_covariance.shape}"
        )
    if prior_sigma.shape != (n_dof,) or np.any(prior_sigma <= 0):
        raise ValueError("prior_sigma must be positive, one value per DOF")
    s2 = np.broadcast_to(np.asarray(noise_scale, dtype=float), (n_visits,)).copy()
    if np.any(s2 <= 0):
        raise ValueError("noise_scale must be positive")

    dof = np.empty((n_visits, n_dof))
    cov = np.empty((n_visits, n_dof, n_dof))
    res = np.empty((n_visits, n_dof, n_dof))
    gain = np.zeros((n_visits, n_dof))
    chi2 = np.empty(n_visits)
    n_used = np.empty(n_visits, dtype=int)

    finite = np.isfinite(wavefront)
    cache = {}
    for i in range(n_visits):
        key = finite[i].tobytes()
        if key not in cache:
            rows = np.flatnonzero(finite[i])
            chol = cho_factor(noise_covariance[np.ix_(rows, rows)], lower=True)[0]
            chol = np.tril(chol)
            cache[key] = (rows, chol) + _whitened_svd(forward[rows], chol, prior_sigma)
        rows, chol, u, sigma, sig, v = cache[key]
        y = solve_triangular(chol, wavefront[i, rows], lower=True)
        b = u.T @ y
        coef = np.zeros(n_dof)
        coef[: len(sigma)] = sigma / (sigma**2 + s2[i]) * b
        x = v @ coef
        dof[i] = prior_sigma * x
        g = sig**2 / (sig**2 + s2[i])
        gain[i] = g
        cov[i] = (prior_sigma[:, None] * (v * (1.0 - g)[None, :]) @ v.T) * prior_sigma[None, :]
        res[i] = (prior_sigma[:, None] * (v * g[None, :]) @ v.T) / prior_sigma[None, :]
        r = y - solve_triangular(chol, forward[rows], lower=True) @ dof[i]
        chi2[i] = r @ r
        n_used[i] = len(rows)
    return MapResult(dof, cov, res, gain, chi2, n_used, s2)


def noise_scale_from_differences(wavefront: np.ndarray, noise_covariance: np.ndarray) -> float:
    """Noise scale ``s^2`` from the differences of consecutive visits.

    The median of ``|L^-1 (w_i+1 - w_i)|^2 / 2`` over consecutive pairs,
    over the median of chi2 with ``n_terms`` degrees of freedom; ``L`` is the
    Cholesky factor of ``N``. Differencing removes anything constant over the
    sequence, so a static intrinsic or slow optical drift does not enter, and
    the median keeps outliers out.

    Parameters
    ----------
    wavefront : `np.ndarray`
        ``(n_visits, n_terms)`` in time order, um of wavefront; rows with a
        non-finite entry are dropped.
    noise_covariance : `np.ndarray`
        ``N``, ``(n_terms, n_terms)``, um**2 of wavefront.

    Returns
    -------
    s2 : `float`
        Dimensionless; `numpy.nan` with fewer than two finite visits.
    """
    w = np.asarray(wavefront, dtype=float)
    w = w[np.all(np.isfinite(w), axis=1)]
    if len(w) < 2:
        return float("nan")
    chol = np.tril(cho_factor(np.asarray(noise_covariance, dtype=float), lower=True)[0])
    d = solve_triangular(chol, (w[1:] - w[:-1]).T, lower=True)
    return float(np.median((d**2).sum(axis=0) / 2.0) / chi2.median(w.shape[1]))
