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

import unittest

import numpy as np

from lsst.ts.ofc import DoubleZernikeStateEstimator, OFCData, invert_map, noise_scale_from_differences

I_ZS = [j for j in range(4, 27) if j not in (20, 21)]


def _problem(rng, n_terms=30, n_dof=8):
    forward = rng.normal(size=(n_terms, n_dof)) * np.logspace(0, -3, n_dof)[None, :]
    a = rng.normal(size=(n_terms, n_terms))
    noise = a @ a.T / n_terms + 0.1 * np.eye(n_terms)
    prior = rng.uniform(0.5, 2.0, n_dof)
    return forward, noise, prior


class TestInvertMap(unittest.TestCase):
    """Test the MAP solve against the normal equations and its limits."""

    def setUp(self) -> None:
        self.rng = np.random.default_rng(7)

    def test_matches_normal_equations(self) -> None:
        forward, noise, prior = _problem(self.rng)
        w = self.rng.normal(size=(3, forward.shape[0]))
        s2 = np.array([0.5, 1.0, 3.0])
        out = invert_map(w, forward, noise, prior, s2)
        ninv = np.linalg.inv(noise)
        for i in range(3):
            h = forward.T @ ninv @ forward / s2[i] + np.diag(1 / prior**2)
            c = np.linalg.inv(h)
            np.testing.assert_allclose(out.dof[i], c @ forward.T @ ninv @ w[i] / s2[i], rtol=1e-8, atol=1e-12)
            np.testing.assert_allclose(out.cov[i], c, rtol=1e-8, atol=1e-14)
            np.testing.assert_allclose(out.resolution[i], c @ forward.T @ ninv @ forward / s2[i], atol=1e-10)
            r = w[i] - forward @ out.dof[i]
            self.assertAlmostEqual(out.chi2[i], r @ ninv @ r, places=8)

    def test_wide_prior_is_generalized_least_squares(self) -> None:
        forward, noise, _ = _problem(self.rng, n_dof=4)
        forward = self.rng.normal(size=(30, 4))
        w = self.rng.normal(size=30)
        out = invert_map(w, forward, noise, np.full(4, 1e6))
        ninv = np.linalg.inv(noise)
        gls = np.linalg.solve(forward.T @ ninv @ forward, forward.T @ ninv @ w)
        np.testing.assert_allclose(out.dof[0], gls, rtol=1e-6)
        np.testing.assert_allclose(np.diag(out.resolution[0]), 1.0, atol=1e-6)

    def test_narrow_prior_returns_the_prior(self) -> None:
        forward, noise, prior = _problem(self.rng)
        out = invert_map(self.rng.normal(size=30), forward, noise, prior * 1e-8)
        np.testing.assert_allclose(out.dof[0], 0.0, atol=1e-7)
        np.testing.assert_allclose(np.diag(out.cov[0]), (prior * 1e-8) ** 2, rtol=1e-6)
        np.testing.assert_allclose(out.gain[0], 0.0, atol=1e-6)

    def test_missing_terms_are_marginalized(self) -> None:
        forward, noise, prior = _problem(self.rng)
        w = self.rng.normal(size=30)
        w_missing = w.copy()
        w_missing[[3, 17]] = np.nan
        keep = np.setdiff1d(np.arange(30), [3, 17])
        out = invert_map(w_missing, forward, noise, prior)
        ref = invert_map(w[keep], forward[keep], noise[np.ix_(keep, keep)], prior)
        np.testing.assert_allclose(out.dof, ref.dof, rtol=1e-10)
        self.assertEqual(out.n_terms[0], 28)

    def test_expected_chi2(self) -> None:
        forward, noise, prior = _problem(self.rng, n_terms=40, n_dof=10)
        s2 = 2.0
        n = 4000
        d = self.rng.normal(size=(n, 10)) * prior[None, :]
        e = self.rng.multivariate_normal(np.zeros(40), s2 * noise, size=n)
        out = invert_map(d @ forward.T + e, forward, noise, prior, s2)
        self.assertAlmostEqual(np.mean(out.chi2 / s2) / out.residual_dof()[0], 1.0, delta=0.02)

    def test_rejects_bad_inputs(self) -> None:
        forward, noise, prior = _problem(self.rng)
        with self.assertRaises(ValueError):
            invert_map(np.zeros(29), forward, noise, prior)
        with self.assertRaises(ValueError):
            invert_map(np.zeros(30), forward, noise, -prior)
        with self.assertRaises(ValueError):
            invert_map(np.zeros(30), forward, noise, prior, noise_scale=0.0)


class TestNoiseScale(unittest.TestCase):
    """noise_scale_from_differences recovers s^2 despite an offset."""

    def test_recovers_scale(self) -> None:
        rng = np.random.default_rng(5)
        _, noise, _ = _problem(rng)
        w = rng.multivariate_normal(np.zeros(30), 2.5 * noise, size=3000) + 7.0
        self.assertAlmostEqual(noise_scale_from_differences(w, noise), 2.5, delta=0.1)
        self.assertTrue(np.isnan(noise_scale_from_differences(w[:1], noise)))


class TestDzEstimatorMap(unittest.TestCase):
    """dof_map and vmode_map on the DZ estimator."""

    def setUp(self) -> None:
        self.est = DoubleZernikeStateEstimator(OFCData("lsst"), I_ZS, 1, 6, 50, n_dof=50)
        self.rng = np.random.default_rng(3)

    def test_sensitivity_is_full_rank_forward(self) -> None:
        np.testing.assert_allclose(
            self.est.sensitivity(), self.est.forward_operator(), rtol=1e-10, atol=1e-14
        )

    def test_wide_prior_matches_untruncated_recovery(self) -> None:
        w = self.rng.normal(size=(2, len(self.est.kj_grid))) * 0.01
        out = self.est.dof_map(w, np.eye(len(w[0])), np.full(50, 1e9))
        ref = self.est.dof(self.est.project_amplitudes(w))
        np.testing.assert_allclose(out.dof, ref, rtol=1e-5, atol=1e-8)
        amp, cov = self.est.vmode_map(out)
        np.testing.assert_allclose(amp, self.est.vmodes(self.est.project_amplitudes(w)), rtol=1e-5, atol=1e-8)
        self.assertEqual(cov.shape, (2, 50, 50))
