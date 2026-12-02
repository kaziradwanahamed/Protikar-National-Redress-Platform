/*
 * Bangladesh Administrative Geo — shared cascading picker engine.
 *
 * Loads static/portal/data/bd_locations.json (8 divisions, 64 districts, 12 city
 * corporations) and exposes:
 *   - window.BDGeo          : data access + nearest-centroid matching
 *   - window.bdLocationPicker: Alpine component factory for the cascading picker
 *
 * Two-way sync is event-based so it is reusable across templates:
 *   - Picker selection  -> dispatches "bdgeo:pan"   {lat, lon, label, zoom}
 *   - Map / Live GPS    -> dispatches "bdgeo:locate" {lat, lon}  (picker auto-selects)
 */
(function () {
  "use strict";

  var DATA_URL = "/static/portal/data/bd_locations.json";

  var BDGeo = {
    data: null,
    ready: null,
    load: function () {
      if (this.ready) return this.ready;
      var self = this;
      this.ready = fetch(DATA_URL)
        .then(function (r) { return r.json(); })
        .then(function (d) { self.data = d; return d; });
      return this.ready;
    },
    divisions: function () { return this.data ? this.data.divisions : []; },
    division: function (code) {
      return this.divisions().filter(function (d) { return d.code === code; })[0] || null;
    },
    districts: function (divCode) {
      var d = this.division(divCode);
      return d ? d.districts : [];
    },
    district: function (fullCode) {
      var divs = this.divisions();
      for (var i = 0; i < divs.length; i++) {
        var hit = divs[i].districts.filter(function (x) { return x.code === fullCode; })[0];
        if (hit) return hit;
      }
      return null;
    },
    cityCorpsFor: function (distCode) {
      return this.data ? this.data.city_corporations.filter(function (c) { return c.district === distCode; }) : [];
    },
    cityCorp: function (code) {
      return this.data ? this.data.city_corporations.filter(function (c) { return c.code === code; })[0] || null : null;
    },
    haversine: function (aLat, aLon, bLat, bLon) {
      var R = 6371, toRad = Math.PI / 180;
      var dLat = (bLat - aLat) * toRad, dLon = (bLon - aLon) * toRad;
      var s = Math.sin(dLat / 2) * Math.sin(dLat / 2) +
        Math.cos(aLat * toRad) * Math.cos(bLat * toRad) * Math.sin(dLon / 2) * Math.sin(dLon / 2);
      return R * 2 * Math.atan2(Math.sqrt(s), Math.sqrt(1 - s));
    },
    nearest: function (lat, lon) {
      var best = null, bestDiv = null, bestKm = Infinity, divs = this.divisions();
      for (var i = 0; i < divs.length; i++) {
        for (var j = 0; j < divs[i].districts.length; j++) {
          var d = divs[i].districts[j];
          var km = this.haversine(lat, lon, d.lat, d.lon);
          if (km < bestKm) { bestKm = km; best = d; bestDiv = divs[i]; }
        }
      }
      var cc = null, ccKm = Infinity;
      if (best) {
        var ccs = this.cityCorpsFor(best.code);
        for (var k = 0; k < ccs.length; k++) {
          var ckm = this.haversine(lat, lon, ccs[k].lat, ccs[k].lon);
          if (ckm < ccKm) { ccKm = ckm; cc = ccs[k]; }
        }
      }
      return { division: bestDiv, district: best, distanceKm: bestKm, cityCorp: cc, ccDistanceKm: ccKm };
    }
  };
  window.BDGeo = BDGeo;

  window.bdLocationPicker = function () {
    return {
      loaded: false,
      lang: (document.documentElement.lang === "bn") ? "bn" : "en",
      divisionCode: "",
      districtCode: "",
      areaType: "rural",          // "rural" | "citycorp"
      upazilaCode: "",
      cityCorpCode: "",
      unionText: "",
      wardNo: "",
      adminGeoCode: "",
      _divisions: [],
      _districts: [],
      _upazilas: [],
      _cityCorps: [],
      _unions: [],

      init: function () {
        var self = this;
        BDGeo.load().then(function () {
          self._divisions = BDGeo.divisions();
          self.loaded = true;
        });
        window.addEventListener("bdgeo:locate", function (e) {
          self.syncFromGps(e.detail.lat, e.detail.lon);
        });
      },

      label: function (o) { return (this.lang === "bn" && o && o.bn) ? o.bn : (o ? o.en : ""); },

      onDivisionChange: function () {
        this._districts = BDGeo.districts(this.divisionCode);
        this.districtCode = ""; this._upazilas = []; this._cityCorps = [];
        this.upazilaCode = ""; this.cityCorpCode = ""; this.unionText = ""; this.wardNo = ""; this._unions = [];
        this.areaType = "rural";
        this.recompute();
      },
      onDistrictChange: function () {
        var d = BDGeo.district(this.districtCode);
        this._upazilas = d ? d.upazilas : [];
        this._cityCorps = BDGeo.cityCorpsFor(this.districtCode);
        this.upazilaCode = ""; this.cityCorpCode = ""; this.unionText = ""; this.wardNo = ""; this._unions = [];
        if (this._cityCorps.length === 0) this.areaType = "rural";
        this.recompute();
        if (d) this.pan(d.lat, d.lon, this.label(d), 11);
      },
      onAreaTypeChange: function () {
        this.upazilaCode = ""; this.cityCorpCode = ""; this.unionText = ""; this.wardNo = ""; this._unions = [];
        this.recompute();
      },
      onUpazilaChange: function () {
        var u = this._upazilas.filter(function (x) { return x.code === this.upazilaCode; }.bind(this))[0];
        this._unions = (u && u.unions) ? u.unions : [];
        this.recompute();
        if (u && u.lat) this.pan(u.lat, u.lon, this.label(u), 13);
      },
      onCityCorpChange: function () {
        var c = BDGeo.cityCorp(this.cityCorpCode);
        this.recompute();
        if (c) this.pan(c.lat, c.lon, this.label(c), 12);
      },

      wardOptions: function () {
        var c = (this.areaType === "citycorp") ? BDGeo.cityCorp(this.cityCorpCode) : null;
        var max = (c && c.wards) ? c.wards : 99;   // rural/union fallback: wards 1..99
        var out = [];
        for (var i = 1; i <= max; i++) out.push(i);
        return out;
      },

      recompute: function () {
        // Most specific BBS code selected: upazila (rural) > district > division.
        var code = this.divisionCode || "";
        if (this.districtCode) code = this.districtCode;
        if (this.areaType === "rural" && this.upazilaCode) code = this.upazilaCode;
        this.adminGeoCode = code;
      },

      pan: function (lat, lon, label, zoom) {
        window.dispatchEvent(new CustomEvent("bdgeo:pan", {
          detail: { lat: lat, lon: lon, label: label, zoom: zoom || 12 }
        }));
      },

      syncFromGps: function (lat, lon) {
        if (!this.loaded) return;
        var m = BDGeo.nearest(Number(lat), Number(lon));
        if (!m.division || !m.district) return;
        this.divisionCode = m.division.code;
        this._districts = BDGeo.districts(this.divisionCode);
        this.districtCode = m.district.code;
        this._upazilas = BDGeo.district(this.districtCode).upazilas;
        this._cityCorps = BDGeo.cityCorpsFor(this.districtCode);
        this._unions = [];
        if (m.cityCorp && m.ccDistanceKm < 10) {
          this.areaType = "citycorp";
          this.cityCorpCode = m.cityCorp.code;
          this.upazilaCode = "";
        } else {
          this.areaType = "rural";
          this.cityCorpCode = "";
        }
        this.recompute();
      },

      // ---- structured-text getters for the submitted hidden fields ----
      divisionName: function () { var d = BDGeo.division(this.divisionCode); return d ? d.en : ""; },
      districtName: function () { var d = BDGeo.district(this.districtCode); return d ? d.en : ""; },
      areaName: function () {
        if (this.areaType === "citycorp") { var c = BDGeo.cityCorp(this.cityCorpCode); return c ? c.en : ""; }
        var u = this._upazilas.filter(function (x) { return x.code === this.upazilaCode; }.bind(this))[0];
        return u ? u.en : "";
      }
    };
  };
})();
