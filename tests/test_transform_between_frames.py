# SPDX-License-Identifier:  MPL-2.0
import unittest

import numpy as np
from rdflib import RDF
from test_coord_selection import _add_coord, _base_graph

from rdf_utils.models.geom_coord import (
    PoseCoordModel,
    compose_pose_coords,
    is_sampled,
    set_coord_vectorxyz,
)
from rdf_utils.models.vocab import (
    URI_DISTRIB_TYPE_SAMPLED_QUANTITY,
    URI_GEOM_PRED_W,
    URI_GEOM_PRED_X,
    URI_GEOM_PRED_Y,
    URI_GEOM_PRED_Z,
)


class ComposePoseCoordsTest(unittest.TestCase):
    def setUp(self):
        self.graph = _base_graph()
        pose_coord, self.position, self.orientation = _add_coord(self.graph, "coord")
        for component in (self.position, self.orientation):
            self.graph.add((component, RDF.type, URI_DISTRIB_TYPE_SAMPLED_QUANTITY))
        self.coord = PoseCoordModel(pose_coord, self.graph)

    def test_reverse_pose_composition(self):
        for inverted, translation in ((False, (1, 2, 3)), (True, (-1, -2, -3))):
            transform = compose_pose_coords([(self.coord, inverted)], self.graph)
            assert np.allclose(transform.translation, translation)

    def test_sampling_status_of_pose_components(self):
        assert is_sampled(self.coord, self.graph)
        for component, predicates in (
            (self.position, (URI_GEOM_PRED_X, URI_GEOM_PRED_Y, URI_GEOM_PRED_Z)),
            (
                self.orientation,
                (URI_GEOM_PRED_X, URI_GEOM_PRED_Y, URI_GEOM_PRED_Z, URI_GEOM_PRED_W),
            ),
        ):
            for predicate in predicates:
                self.graph.remove((component, predicate, None))
            assert not is_sampled(self.coord, self.graph)
            set_coord_vectorxyz(self.coord.position_coord, (1.0, 2.0, 3.0), self.graph)


if __name__ == "__main__":
    unittest.main()
