/* 由 tools/gen_data.py 生成，请勿手改。坐标单位 nm，场景单位即 nm。 */
window.SCENE_DATA = {
  "generator": "tools/gen_data.py",
  "molecule": {
    "name": "乙醇",
    "formula": "C2H6O",
    "atom_count": 9,
    "bond_count": 8
  },
  "units": {
    "length": "nm",
    "scene_unit": "nm"
  },
  "elements": {
    "C": {
      "name": "碳",
      "color": "#2B2D33",
      "radius_nm": 0.036
    },
    "H": {
      "name": "氢",
      "color": "#FFFFFF",
      "radius_nm": 0.024
    },
    "O": {
      "name": "氧",
      "color": "#E1251B",
      "radius_nm": 0.034
    }
  },
  "atoms": [
    {
      "id": "C1",
      "element": "C",
      "x": 0.0,
      "y": 0.0,
      "z": 0.0
    },
    {
      "id": "C2",
      "element": "C",
      "x": 0.153,
      "y": 0.0,
      "z": 0.0
    },
    {
      "id": "O1",
      "element": "O",
      "x": 0.2007,
      "y": 0.1348,
      "z": 0.0
    },
    {
      "id": "H1",
      "element": "H",
      "x": -0.0363,
      "y": -0.1028,
      "z": 0.0
    },
    {
      "id": "H2",
      "element": "H",
      "x": -0.0363,
      "y": 0.0514,
      "z": -0.089
    },
    {
      "id": "H3",
      "element": "H",
      "x": -0.0363,
      "y": 0.0514,
      "z": 0.089
    },
    {
      "id": "H4",
      "element": "H",
      "x": 0.1893,
      "y": -0.0514,
      "z": -0.089
    },
    {
      "id": "H5",
      "element": "H",
      "x": 0.1893,
      "y": -0.0514,
      "z": 0.089
    },
    {
      "id": "H6",
      "element": "H",
      "x": 0.2967,
      "y": 0.1332,
      "z": 0.0
    }
  ],
  "bonds": [
    {
      "a": "C1",
      "b": "C2",
      "length_nm": 0.153
    },
    {
      "a": "C2",
      "b": "O1",
      "length_nm": 0.143
    },
    {
      "a": "C1",
      "b": "H1",
      "length_nm": 0.109
    },
    {
      "a": "C1",
      "b": "H2",
      "length_nm": 0.109
    },
    {
      "a": "C1",
      "b": "H3",
      "length_nm": 0.109
    },
    {
      "a": "C2",
      "b": "H4",
      "length_nm": 0.109
    },
    {
      "a": "C2",
      "b": "H5",
      "length_nm": 0.109
    },
    {
      "a": "O1",
      "b": "H6",
      "length_nm": 0.096
    }
  ],
  "camera": {
    "fov_deg": 20,
    "azimuth_deg": 36,
    "elevation_deg": 26,
    "distance_nm": 1.37,
    "elevation_min_deg": -30,
    "elevation_max_deg": 75,
    "distance_min_nm": 0.65,
    "distance_max_nm": 2.8,
    "ground_clearance_nm": 0.03,
    "target_to_ground": [
      1,
      3
    ]
  }
};
