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
