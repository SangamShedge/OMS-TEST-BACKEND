from django.db import transaction
from django.db.models import Q
from rest_framework import status
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView
from common.permissions import SuperAdminOnlyMixin

from .models import StateMaster, DistrictMaster, TalukaMaster
from .serializers import (
    StateCreateSerializer,
    StateListSerializer,
    DistrictCreateSerializer,
    DistrictListSerializer,
    TalukaCreateSerializer,
    TalukaListSerializer,
)
from app.audit.services import log_activity


def _with_inactive(request):
    """Batch 42: super admins may list deactivated rows too (include_inactive: true) to re-activate them."""
    return request.data.get("include_inactive") is True and bool(getattr(request.user, "is_superuser", False))


# =========================================================
# STATE CREATE
# =========================================================
class StateCreateAPIView(SuperAdminOnlyMixin, APIView):
    permission_classes = [IsAuthenticated]

    @transaction.atomic
    def post(self, request):
        serializer = StateCreateSerializer(data=request.data)
        if not serializer.is_valid():
            return Response({
                "status": False,
                "message": "Validation failed.",
                "errors": serializer.errors,
            }, status=status.HTTP_400_BAD_REQUEST)

        state = serializer.save()

        # Audit log
        log_activity(
            request=request,
            action="CREATE",
            module="LOCATION",
            object_type="State",
            object_id=state.id,
            description=f"State '{state.state_name}' created.",
            new_data=StateListSerializer(state).data,
        )

        return Response({
            "status": True,
            "message": "State created successfully.",
            "data": StateListSerializer(state).data,
        }, status=status.HTTP_201_CREATED)


# =========================================================
# STATE DEACTIVATE
# =========================================================
class StateDeactivateAPIView(SuperAdminOnlyMixin, APIView):
    permission_classes = [IsAuthenticated]

    @transaction.atomic
    def post(self, request):
        state_id = request.data.get("state_id")
        if not state_id:
            return Response({
                "status": False,
                "message": "state_id is required.",
            }, status=status.HTTP_400_BAD_REQUEST)

        state = StateMaster.objects.filter(id=state_id, is_active=True).first()
        if not state:
            return Response({
                "status": False,
                "message": "State not found.",
            }, status=status.HTTP_404_NOT_FOUND)

        old_data = {"is_active": state.is_active, "state_name": state.state_name}

        state.is_active = False
        state.save(update_fields=["is_active"])

        log_activity(
            request=request,
            action="DELETE",
            module="LOCATION",
            object_type="State",
            object_id=state.id,
            description=f"State '{state.state_name}' deactivated.",
            old_data=old_data,
            new_data={"is_active": False},
        )

        return Response({
            "status": True,
            "message": "State deactivated successfully.",
        })


# =========================================================
# STATE LIST
# =========================================================
class StateListAPIView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request):
        states = StateMaster.objects.all() if _with_inactive(request) else StateMaster.objects.filter(is_active=True)
        search = request.data.get("search")
        if search:
            states = states.filter(
                Q(state_name__icontains=search) |
                Q(state_code__icontains=search)
            )
        states = states.order_by("state_name")
        serializer = StateListSerializer(states, many=True)
        return Response({
            "status": True,
            "message": "States fetched successfully.",
            "data": serializer.data,
        })


# =========================================================
# DISTRICT CREATE
# =========================================================
class DistrictCreateAPIView(SuperAdminOnlyMixin, APIView):
    permission_classes = [IsAuthenticated]

    @transaction.atomic
    def post(self, request):
        serializer = DistrictCreateSerializer(data=request.data)
        if not serializer.is_valid():
            return Response({
                "status": False,
                "message": "Validation failed.",
                "errors": serializer.errors,
            }, status=status.HTTP_400_BAD_REQUEST)

        district = serializer.save()

        log_activity(
            request=request,
            action="CREATE",
            module="LOCATION",
            object_type="District",
            object_id=district.id,
            description=f"District '{district.district_name}' created.",
            new_data=DistrictListSerializer(district).data,
        )

        return Response({
            "status": True,
            "message": "District created successfully.",
            "data": DistrictListSerializer(district).data,
        }, status=status.HTTP_201_CREATED)


# =========================================================
# DISTRICT DEACTIVATE
# =========================================================
class DistrictDeactivateAPIView(SuperAdminOnlyMixin, APIView):
    permission_classes = [IsAuthenticated]

    @transaction.atomic
    def post(self, request):
        district_id = request.data.get("district_id")
        if not district_id:
            return Response({
                "status": False,
                "message": "district_id is required.",
            }, status=status.HTTP_400_BAD_REQUEST)

        district = DistrictMaster.objects.filter(id=district_id, is_active=True).first()
        if not district:
            return Response({
                "status": False,
                "message": "District not found.",
            }, status=status.HTTP_404_NOT_FOUND)

        old_data = {"is_active": district.is_active, "district_name": district.district_name}

        district.is_active = False
        district.save(update_fields=["is_active"])

        log_activity(
            request=request,
            action="DELETE",
            module="LOCATION",
            object_type="District",
            object_id=district.id,
            description=f"District '{district.district_name}' deactivated.",
            old_data=old_data,
            new_data={"is_active": False},
        )

        return Response({
            "status": True,
            "message": "District deactivated successfully.",
        })


# =========================================================
# DISTRICT LIST
# =========================================================
class DistrictListAPIView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request):
        districts = DistrictMaster.objects.all() if _with_inactive(request) else DistrictMaster.objects.filter(is_active=True)
        state_id = request.data.get("state_id")
        if state_id:
            districts = districts.filter(state_id=state_id)
        search = request.data.get("search")
        if search:
            districts = districts.filter(district_name__icontains=search)
        districts = districts.order_by("district_name")
        serializer = DistrictListSerializer(districts, many=True)
        return Response({
            "status": True,
            "message": "Districts fetched successfully.",
            "data": serializer.data,
        })


# =========================================================
# TALUKA CREATE
# =========================================================
class TalukaCreateAPIView(SuperAdminOnlyMixin, APIView):
    permission_classes = [IsAuthenticated]

    @transaction.atomic
    def post(self, request):
        serializer = TalukaCreateSerializer(data=request.data)
        if not serializer.is_valid():
            return Response({
                "status": False,
                "message": "Validation failed.",
                "errors": serializer.errors,
            }, status=status.HTTP_400_BAD_REQUEST)

        taluka = serializer.save()

        log_activity(
            request=request,
            action="CREATE",
            module="LOCATION",
            object_type="Taluka",
            object_id=taluka.id,
            description=f"Taluka '{taluka.taluka_name}' created.",
            new_data=TalukaListSerializer(taluka).data,
        )

        return Response({
            "status": True,
            "message": "Taluka created successfully.",
            "data": TalukaListSerializer(taluka).data,
        }, status=status.HTTP_201_CREATED)


# =========================================================
# TALUKA DEACTIVATE
# =========================================================
class TalukaDeactivateAPIView(SuperAdminOnlyMixin, APIView):
    permission_classes = [IsAuthenticated]

    @transaction.atomic
    def post(self, request):
        taluka_id = request.data.get("taluka_id")
        if not taluka_id:
            return Response({
                "status": False,
                "message": "taluka_id is required.",
            }, status=status.HTTP_400_BAD_REQUEST)

        taluka = TalukaMaster.objects.filter(id=taluka_id, is_active=True).first()
        if not taluka:
            return Response({
                "status": False,
                "message": "Taluka not found.",
            }, status=status.HTTP_404_NOT_FOUND)

        old_data = {"is_active": taluka.is_active, "taluka_name": taluka.taluka_name}

        taluka.is_active = False
        taluka.save(update_fields=["is_active"])

        log_activity(
            request=request,
            action="DELETE",
            module="LOCATION",
            object_type="Taluka",
            object_id=taluka.id,
            description=f"Taluka '{taluka.taluka_name}' deactivated.",
            old_data=old_data,
            new_data={"is_active": False},
        )

        return Response({
            "status": True,
            "message": "Taluka deactivated successfully.",
        })


# =========================================================
# TALUKA LIST
# =========================================================
class TalukaListAPIView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request):
        talukas = TalukaMaster.objects.all() if _with_inactive(request) else TalukaMaster.objects.filter(is_active=True)
        district_id = request.data.get("district_id")
        if district_id:
            talukas = talukas.filter(district_id=district_id)
        search = request.data.get("search")
        if search:
            talukas = talukas.filter(taluka_name__icontains=search)
        talukas = talukas.order_by("taluka_name")
        serializer = TalukaListSerializer(talukas, many=True)
        return Response({
            "status": True,
            "message": "Talukas fetched successfully.",
            "data": serializer.data,
        })

# =========================================================
# PINCODE DIRECTORY (batch 35)
# =========================================================
from django.db.models import Count, Max  # noqa: E402

from .models import PincodeOffice  # noqa: E402
from . import pincode as pin_svc  # noqa: E402


class PincodeLookupAPIView(APIView):
    """{"pincode": "504296"} -> state / district (+ master ids), talukas, cities, localities, lat/long.
    Unknown pincode -> 200 with found=false so the form falls back to manual entry."""
    permission_classes = [IsAuthenticated]

    def post(self, request):
        pin = str(request.data.get("pincode") or "").strip()
        if not pin_svc.PIN_RE.match(pin):
            return Response({"status": False, "message": "Enter a valid 6-digit pincode.",
                             "errors": {"pincode": ["Enter a valid 6-digit pincode."]}},
                            status=status.HTTP_400_BAD_REQUEST)
        data = pin_svc.lookup(pin)
        if data is None:
            return Response({"status": True, "message": "Pincode not found. Enter the address manually.",
                             "data": {"found": False, "pincode": pin}})
        return Response({"status": True, "message": "Pincode details fetched successfully.", "data": data})


class PincodeSearchAPIView(APIView):
    """Type-ahead: {"search": "5042" | "asifa", "state_id": optional, "limit": 20 (max 50)}."""
    permission_classes = [IsAuthenticated]

    def post(self, request):
        term = " ".join(str(request.data.get("search") or "").split())
        if len(term) < 3:
            return Response({"status": False, "message": "Type at least 3 characters.",
                             "errors": {"search": ["Type at least 3 characters."]}},
                            status=status.HTTP_400_BAD_REQUEST)
        try:
            limit = max(1, min(int(request.data.get("limit") or 20), 50))
        except (TypeError, ValueError):
            limit = 20
        state = None
        state_id = request.data.get("state_id")
        if state_id:
            state = StateMaster.objects.filter(id=state_id, is_active=True).first()
            if state is None:
                return Response({"status": False, "message": "State not found."},
                                status=status.HTTP_404_NOT_FOUND)
        match, rows = pin_svc.search(term, state, limit)
        return Response({"status": True, "message": "Pincodes fetched successfully.",
                         "data": rows, "match": match})


class PincodeStatusAPIView(SuperAdminOnlyMixin, APIView):
    """Super admin: is the pincode directory loaded, and how complete is it."""
    permission_classes = [IsAuthenticated]

    def post(self, request):
        agg = PincodeOffice.objects.aggregate(offices=Count("id"), pincodes=Count("pincode", distinct=True),
                                              imported_at=Max("created_at"))
        with_taluka = PincodeOffice.objects.exclude(taluka=None).values("pincode").distinct().count()
        with_coords = PincodeOffice.objects.filter(latitude__isnull=False).count()
        by_state = [{"state": r["state__state_name"] or "", "state_id": r["state_id"], "pincodes": r["pincodes"]}
                    for r in PincodeOffice.objects.values("state_id", "state__state_name")
                    .annotate(pincodes=Count("pincode", distinct=True)).order_by("state__state_name")]
        return Response({"status": True, "message": "Pincode directory status.", "data": {
            "loaded": bool(agg["offices"]), "offices": agg["offices"], "pincodes": agg["pincodes"],
            "pincodes_with_taluka": with_taluka, "offices_with_location": with_coords,
            "imported_at": agg["imported_at"], "by_state": by_state,
        }})


# =========================================================
# BATCH 42: UPDATE (rename / code / move / re-activate) — super admin
# Same duplicate rule as create: no two rows with the same name (any case / spacing / old spelling)
# under one parent. Note: import_pincodes renames rows to the official spelling unless --keep-names.
# =========================================================

def _bad(message, errors=None, code=status.HTTP_400_BAD_REQUEST):
    body = {"status": False, "message": message}
    if errors:
        body["errors"] = errors
    return Response(body, status=code)


def _clean_name(value):
    return " ".join(str(value or "").split())


def _active_flag(data):
    if "is_active" not in data:
        return None, None
    v = data.get("is_active")
    if not isinstance(v, bool):
        return None, {"is_active": ["Send true or false."]}
    return v, None


class StateUpdateAPIView(SuperAdminOnlyMixin, APIView):
    """#SU {state_id, state_name?, state_code?, is_active?}"""
    permission_classes = [IsAuthenticated]

    @transaction.atomic
    def post(self, request):
        st = StateMaster.objects.filter(id=request.data.get("state_id") or 0).first()
        if st is None:
            return _bad("State not found.", code=status.HTTP_404_NOT_FOUND)
        old = StateListSerializer(st).data
        errors, fields = {}, []
        if "state_name" in request.data:
            name = _clean_name(request.data.get("state_name"))
            k = pin_svc.key(name)
            if not name:
                errors["state_name"] = ["Required."]
            elif any(pin_svc.key(n) == k for n in StateMaster.objects.exclude(id=st.id).values_list("state_name", flat=True)):
                errors["state_name"] = ["A state with this name already exists."]
            else:
                st.state_name = name
                fields.append("state_name")
        if "state_code" in request.data:
            code = str(request.data.get("state_code") or "").strip().upper()
            if not code or len(code) > 5:
                errors["state_code"] = ["1 to 5 characters."]
            elif StateMaster.objects.exclude(id=st.id).filter(state_code__iexact=code).exists():
                errors["state_code"] = ["This code is used by another state."]
            else:
                st.state_code = code
                fields.append("state_code")
        active, err = _active_flag(request.data)
        if err:
            errors.update(err)
        elif active is not None:
            st.is_active = active
            fields.append("is_active")
        if errors:
            return _bad("Validation failed.", errors)
        if not fields:
            return _bad("Nothing to change.")
        st.save(update_fields=fields + ["updated_at"])
        log_activity(request=request, action="UPDATE", module="LOCATION", object_type="State", object_id=st.id,
                     description=f"State '{st.state_name}' updated.", old_data=old, new_data=StateListSerializer(st).data)
        return Response({"status": True, "message": "State updated successfully.", "data": StateListSerializer(st).data})


class DistrictUpdateAPIView(SuperAdminOnlyMixin, APIView):
    """#SU {district_id, district_name?, is_active?}"""
    permission_classes = [IsAuthenticated]

    @transaction.atomic
    def post(self, request):
        d = DistrictMaster.objects.filter(id=request.data.get("district_id") or 0).select_related("state").first()
        if d is None:
            return _bad("District not found.", code=status.HTTP_404_NOT_FOUND)
        old = DistrictListSerializer(d).data
        errors, fields = {}, []
        if "district_name" in request.data:
            name = _clean_name(request.data.get("district_name"))
            k = pin_svc.key(name)
            if not name:
                errors["district_name"] = ["Required."]
            elif any(pin_svc.key(n) == k for n in DistrictMaster.objects.filter(state=d.state).exclude(id=d.id)
                     .values_list("district_name", flat=True)):
                errors["district_name"] = ["This district already exists in the state."]
            else:
                d.district_name = name
                fields.append("district_name")
        active, err = _active_flag(request.data)
        if err:
            errors.update(err)
        elif active is not None:
            if active and not d.state.is_active:
                errors["is_active"] = ["Activate the state first."]
            else:
                d.is_active = active
                fields.append("is_active")
        if errors:
            return _bad("Validation failed.", errors)
        if not fields:
            return _bad("Nothing to change.")
        d.save(update_fields=fields + ["updated_at"])
        log_activity(request=request, action="UPDATE", module="LOCATION", object_type="District", object_id=d.id,
                     description=f"District '{d.district_name}' updated.", old_data=old,
                     new_data=DistrictListSerializer(d).data)
        return Response({"status": True, "message": "District updated successfully.", "data": DistrictListSerializer(d).data})


class TalukaUpdateAPIView(SuperAdminOnlyMixin, APIView):
    """#SU {taluka_id, taluka_name?, district_id? (move), is_active?}. Moving keeps linked pincode offices in step."""
    permission_classes = [IsAuthenticated]

    @transaction.atomic
    def post(self, request):
        t = TalukaMaster.objects.filter(id=request.data.get("taluka_id") or 0).select_related("district", "state").first()
        if t is None:
            return _bad("Taluka not found.", code=status.HTTP_404_NOT_FOUND)
        old = TalukaListSerializer(t).data
        errors, fields = {}, []
        target = t.district
        if request.data.get("district_id") and int(request.data.get("district_id")) != t.district_id:
            target = DistrictMaster.objects.filter(id=request.data.get("district_id")).select_related("state").first()
            if target is None:
                errors["district_id"] = ["District not found."]
            else:
                fields += ["district", "state"]
        name = t.taluka_name
        if "taluka_name" in request.data:
            name = _clean_name(request.data.get("taluka_name"))
            if not name:
                errors["taluka_name"] = ["Required."]
            else:
                fields.append("taluka_name")
        if not errors and ("taluka_name" in fields or "district" in fields):
            k = pin_svc.key(name)
            if any(pin_svc.key(n) == k for n in TalukaMaster.objects.filter(district=target).exclude(id=t.id)
                   .values_list("taluka_name", flat=True)):
                errors["taluka_name"] = ["This taluka already exists in the district."]
        active, err = _active_flag(request.data)
        if err:
            errors.update(err)
        elif active is not None:
            if active and target is not None and not target.is_active:
                errors["is_active"] = ["Activate the district first."]
            else:
                fields.append("is_active")
        if errors:
            return _bad("Validation failed.", errors)
        if not fields:
            return _bad("Nothing to change.")
        t.taluka_name = name
        if active is not None:
            t.is_active = active
        if "district" in fields:
            t.district, t.state_id = target, target.state_id
        t.save(update_fields=list(dict.fromkeys(fields)) + ["updated_at"])
        moved = 0
        if "district" in fields:
            moved = PincodeOffice.objects.filter(taluka=t).update(district=target, state_id=target.state_id)
        log_activity(request=request, action="UPDATE", module="LOCATION", object_type="Taluka", object_id=t.id,
                     description=f"Taluka '{t.taluka_name}' updated" + (f"; {moved} post office(s) moved." if moved else "."),
                     old_data=old, new_data=TalukaListSerializer(t).data)
        return Response({"status": True, "message": "Taluka updated successfully.", "data": TalukaListSerializer(t).data,
                         "post_offices_moved": moved})


# =========================================================
# BATCH 43: POST OFFICES (localities) — list / detail / create / update / delete, EXPORT, IMPORT
# Super admin only. Rules live in admin_ops (same duplicate / parent rules as the master APIs).
# =========================================================
from django.conf import settings  # noqa: E402
from django.http import HttpResponse, StreamingHttpResponse  # noqa: E402
from rest_framework.parsers import FormParser, MultiPartParser  # noqa: E402

from . import admin_ops, exporter  # noqa: E402


def office_row(o):
    return {
        "id": o.id, "pincode": o.pincode, "office_name": o.office_name, "locality": o.locality,
        "office_type": o.office_type, "office_type_label": o.get_office_type_display(), "is_delivery": o.is_delivery,
        "taluka_id": o.taluka_id, "taluka_name": o.taluka.taluka_name if o.taluka_id else "",
        "district_id": o.district_id, "district_name": o.district.district_name if o.district_id else "",
        "state_id": o.state_id, "state_name": o.state.state_name if o.state_id else "",
        "head_office": o.head_office, "division": o.division, "region": o.region, "circle": o.circle,
        "latitude": float(o.latitude) if o.latitude is not None else None,
        "longitude": float(o.longitude) if o.longitude is not None else None,
        "created_at": o.created_at,
    }


def _int_or_none(v):
    try:
        return int(v) if v not in (None, "") else None
    except (TypeError, ValueError):
        return "bad"


UNLINKED = {"taluka": {"taluka": None}, "district": {"district": None}, "state": {"state": None}}


class PincodeOfficeListAPIView(SuperAdminOnlyMixin, APIView):
    """#SU always paged. {search?, pincode?, state_id?, district_id?, taluka_id?, office_type?, is_delivery?,
    unlinked? taluka|district|state, page?, page_size? (max 200)}"""
    permission_classes = [IsAuthenticated]

    def post(self, request):
        d = request.data
        qs = PincodeOffice.objects.select_related("state", "district", "taluka")
        ids = {f: _int_or_none(d.get(f)) for f in ("state_id", "district_id", "taluka_id")}
        bad = {f: ["Must be a number."] for f, v in ids.items() if v == "bad"}
        if bad:
            return _bad("Validation failed.", bad)
        for f, v in ids.items():
            if v:
                qs = qs.filter(**{f: v})
        pin = str(d.get("pincode") or "").strip()
        if pin:
            qs = qs.filter(pincode__startswith=pin)
        term = " ".join(str(d.get("search") or "").split())
        if term:
            qs = qs.filter(Q(office_name__icontains=term) | Q(locality__icontains=term) | Q(head_office__icontains=term)
                           | Q(taluka__taluka_name__icontains=term) | Q(pincode__startswith=term))
        ot = str(d.get("office_type") or "").strip().upper()
        if ot:
            if ot not in ("HO", "PO", "BO"):
                return _bad("Validation failed.", {"office_type": ["Use HO, PO or BO."]})
            qs = qs.filter(office_type=ot)
        if isinstance(d.get("is_delivery"), bool):
            qs = qs.filter(is_delivery=d.get("is_delivery"))
        un = str(d.get("unlinked") or "").strip().lower()
        if un:
            if un not in UNLINKED:
                return _bad("Validation failed.", {"unlinked": ["Use taluka, district or state."]})
            qs = qs.filter(**UNLINKED[un])
        try:
            page = max(int(d.get("page") or 1), 1)
            size = min(max(int(d.get("page_size") or 50), 1), 200)
        except (TypeError, ValueError):
            return _bad("page and page_size must be numbers.")
        qs = qs.order_by("pincode", "office_name")
        total = qs.count()
        rows = [office_row(o) for o in qs[(page - 1) * size: page * size]]
        return Response({"status": True, "message": "Post offices fetched successfully.", "data": rows,
                         "pagination": {"page": page, "page_size": size, "total": total,
                                        "total_pages": (total + size - 1) // size if total else 0}})


class PincodeOfficeDetailAPIView(SuperAdminOnlyMixin, APIView):
    """#SU {id}"""
    permission_classes = [IsAuthenticated]

    def post(self, request):
        o = PincodeOffice.objects.select_related("state", "district", "taluka").filter(
            id=_int_or_none(request.data.get("id")) if _int_or_none(request.data.get("id")) != "bad" else 0).first()
        if o is None:
            return _bad("Post office not found.", code=status.HTTP_404_NOT_FOUND)
        return Response({"status": True, "message": "Post office fetched successfully.", "data": office_row(o)})


class PincodeOfficeCreateAPIView(SuperAdminOnlyMixin, APIView):
    """#SU {pincode, office_name, locality?, office_type? HO|PO|BO (default BO), is_delivery?, taluka_id? |
    district_id? | state_id?, head_office?, division?, region?, circle?, latitude?, longitude?}"""
    permission_classes = [IsAuthenticated]

    @transaction.atomic
    def post(self, request):
        try:
            data = admin_ops.office_data_from_request(request.data)
            o, _, _ = admin_ops.save_office(data)
        except admin_ops.Invalid as e:
            return _bad("Validation failed.", e.errors)
        o = PincodeOffice.objects.select_related("state", "district", "taluka").get(id=o.id)
        log_activity(request=request, action="CREATE", module="LOCATION", object_type="PincodeOffice", object_id=o.id,
                     description=f"Post office '{o.office_name}' ({o.pincode}) added.", new_data=office_row(o))
        return Response({"status": True, "message": "Post office added successfully.", "data": office_row(o)},
                        status=status.HTTP_201_CREATED)


class PincodeOfficeUpdateAPIView(SuperAdminOnlyMixin, APIView):
    """#SU {id, any create field}. taluka_id sets district + state from the taluka; send taluka_id: null (with
    district_id / state_id or null) to unlink."""
    permission_classes = [IsAuthenticated]

    @transaction.atomic
    def post(self, request):
        pk = _int_or_none(request.data.get("id"))
        o = PincodeOffice.objects.select_related("state", "district", "taluka").filter(
            id=pk if pk != "bad" else 0).first() if pk else None
        if o is None:
            return _bad("Post office not found.", code=status.HTTP_404_NOT_FOUND)
        old = office_row(o)
        try:
            data = admin_ops.office_data_from_request(request.data)
            if not data:
                return _bad("Nothing to change.")
            o, changed, _ = admin_ops.save_office(data, o)
        except admin_ops.Invalid as e:
            return _bad("Validation failed.", e.errors)
        o = PincodeOffice.objects.select_related("state", "district", "taluka").get(id=o.id)
        if changed:
            log_activity(request=request, action="UPDATE", module="LOCATION", object_type="PincodeOffice",
                         object_id=o.id, description=f"Post office '{o.office_name}' ({o.pincode}) updated.",
                         old_data=old, new_data=office_row(o))
        return Response({"status": True, "message": "Post office updated successfully." if changed else "No changes.",
                         "data": office_row(o), "changed": changed})


class PincodeOfficeDeleteAPIView(SuperAdminOnlyMixin, APIView):
    """#SU {id}. Nothing links to a post office (addresses store plain text), so it is really deleted."""
    permission_classes = [IsAuthenticated]

    @transaction.atomic
    def post(self, request):
        pk = _int_or_none(request.data.get("id"))
        o = PincodeOffice.objects.select_related("state", "district", "taluka").filter(
            id=pk if pk != "bad" else 0).first() if pk else None
        if o is None:
            return _bad("Post office not found.", code=status.HTTP_404_NOT_FOUND)
        old = office_row(o)
        o.delete()
        log_activity(request=request, action="DELETE", module="LOCATION", object_type="PincodeOffice", object_id=pk,
                     description=f"Post office '{old['office_name']}' ({old['pincode']}) deleted.", old_data=old)
        return Response({"status": True, "message": "Post office deleted successfully."})


class LocationExportAPIView(SuperAdminOnlyMixin, APIView):
    """#SU download. {format? xlsx|csv, parts? [states,districts,talukas,pincodes] (xlsx), part? (csv, default
    pincodes), state_id?, district_id?, taluka_id?, include_inactive?}
    xlsx: one workbook; refused when it would hold more than LOCATION_EXPORT_XLSX_MAX_ROWS (50,000) post offices
    -> filter by state, or use csv (streamed, no limit)."""
    permission_classes = [IsAuthenticated]

    def post(self, request):
        d = request.data
        fmt = str(d.get("format") or "xlsx").lower()
        if fmt not in ("xlsx", "csv"):
            return _bad("Validation failed.", {"format": ["Use xlsx or csv."]})
        ids = {f: _int_or_none(d.get(f)) for f in ("state_id", "district_id", "taluka_id")}
        bad = {f: ["Must be a number."] for f, v in ids.items() if v == "bad"}
        if bad:
            return _bad("Validation failed.", bad)
        inc = d.get("include_inactive") is True
        qsets = exporter.querysets(inc, ids["state_id"], ids["district_id"], ids["taluka_id"])
        scope = "_".join(f"{k[:-3]}{v}" for k, v in ids.items() if v) or "all"
        name = f"location_master_{scope}_{exporter.stamp()}"
        if fmt == "csv":
            part = str(d.get("part") or "pincodes").lower()
            if part not in exporter.PARTS:
                return _bad("Validation failed.", {"part": ["Use states, districts, talukas or pincodes."]})
            resp = StreamingHttpResponse(exporter.stream_csv(part, qsets[part]), content_type="text/csv; charset=utf-8")
            resp["Content-Disposition"] = f'attachment; filename="{name}_{part}.csv"'
            log_activity(request=request, action="DOWNLOAD", module="LOCATION", object_type="LocationMaster",
                         description=f"Location master exported ({part}, {scope}, csv).")
            return resp
        parts = d.get("parts") or list(exporter.PARTS)
        if not isinstance(parts, list) or any(p not in exporter.PARTS for p in parts):
            return _bad("Validation failed.", {"parts": ["List of states, districts, talukas, pincodes."]})
        parts = [p for p in exporter.PARTS if p in parts]
        limit = int(getattr(settings, "LOCATION_EXPORT_XLSX_MAX_ROWS", 50000))
        if "pincodes" in parts:
            n = qsets["pincodes"].count()
            if n > limit:
                return _bad(f"{n:,} post offices are too many for one Excel download (limit {limit:,}). "
                            "Pick a state, or download the pincodes as csv.", {"format": ["Use csv or a filter."]})
        content, counts = exporter.xlsx_bytes(parts, qsets, "active + inactive" if inc else "active only (pincodes: all)")
        resp = HttpResponse(content, content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
        resp["Content-Disposition"] = f'attachment; filename="{name}.xlsx"'
        log_activity(request=request, action="DOWNLOAD", module="LOCATION", object_type="LocationMaster",
                     description=f"Location master exported ({', '.join(parts)}, {scope}, xlsx).", new_data=counts)
        return resp


class LocationImportAPIView(SuperAdminOnlyMixin, APIView):
    """#SU multipart {file: exported .xlsx / .csv, confirm? true}. Without confirm: preview only (nothing saved).
    With confirm: saved only when the whole file has no error. id filled = update, id blank = add; never deletes.
    At most LOCATION_IMPORT_MAX_ROWS (5,000) rows per upload."""
    permission_classes = [IsAuthenticated]
    parser_classes = [MultiPartParser, FormParser]

    def post(self, request):
        upload = request.FILES.get("file")
        if upload is None:
            return _bad("Validation failed.", {"file": ["Upload the exported .xlsx or .csv file."]})
        apply = str(request.data.get("confirm") or "").strip().lower() in ("true", "1", "yes")
        try:
            report = admin_ops.run_import(upload, apply=apply)
        except ValueError as e:
            return _bad(str(e), {"file": [str(e)]})
        if report["applied"]:
            log_activity(request=request, action="UPLOAD", module="LOCATION", object_type="LocationMaster",
                         description=f"Location master import: {report['changes_total']} row(s) changed "
                                     f"from '{upload.name}'.", new_data={"counts": report["counts"]})
            return Response({"status": True, "message": f"Import saved: {report['changes_total']} row(s) changed.",
                             "data": report})
        if report["errors_total"]:
            return Response({"status": False, "message": f"{report['errors_total']} row(s) have errors. Fix them and "
                             "upload again; nothing was saved.", "data": report, "errors": report["errors"]},
                            status=status.HTTP_400_BAD_REQUEST)
        return Response({"status": True, "message": f"Preview: {report['changes_total']} row(s) will change. "
                         "Upload again with confirm: true to save.", "data": report})
