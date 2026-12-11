from rest_framework import serializers
from .models import StateMaster, DistrictMaster, TalukaMaster
from .pincode import key


# =========================================================
# STATE CREATE SERIALIZER
# =========================================================
class StateCreateSerializer(serializers.ModelSerializer):
    # The live database has state_code NOT NULL + UNIQUE (the model says
    # optional). Require it here so a missing code is a 400, not a 500.
    state_code = serializers.CharField(max_length=5)

    class Meta:
        model = StateMaster
        fields = ['state_code', 'state_name']

    def validate_state_code(self, value):
        value = value.strip().upper()
        if StateMaster.objects.filter(state_code__iexact=value).exists():
            raise serializers.ValidationError("A state with this code already exists.")
        return value

    def validate_state_name(self, value):
        value = " ".join(value.split())
        # batch 36: same name in another case / spacing / old spelling (Orissa = Odisha) is a duplicate
        k = key(value)
        if any(key(n) == k for n in StateMaster.objects.values_list("state_name", flat=True)):
            raise serializers.ValidationError("A state with this name already exists.")
        return value


# =========================================================
# STATE LIST SERIALIZER
# =========================================================
class StateListSerializer(serializers.ModelSerializer):
    class Meta:
        model = StateMaster
        fields = ['id', 'state_code', 'state_name', 'is_active']        # is_active: batch 42
        read_only_fields = ['id', 'is_active']


# =========================================================
# DISTRICT CREATE SERIALIZER
# =========================================================
class DistrictCreateSerializer(serializers.ModelSerializer):
    # batch 36: was read-only (ModelSerializer treats *_id as read-only), so create never received it
    state_id = serializers.IntegerField()

    class Meta:
        model = DistrictMaster
        fields = ['state_id', 'district_name']

    def validate(self, data):
        # batch 36: no second district with the same name (any case / spacing) in a state
        if not StateMaster.objects.filter(id=data['state_id']).exists():
            raise serializers.ValidationError({"state_id": ["State not found."]})
        name = " ".join(str(data.get('district_name') or '').split())
        k = key(name)
        names = DistrictMaster.objects.filter(state_id=data.get('state_id')).values_list("district_name", flat=True)
        if k and any(key(n) == k for n in names):
            raise serializers.ValidationError({"district_name": ["This district already exists in the state."]})
        data['district_name'] = name
        return data


# =========================================================
# DISTRICT LIST SERIALIZER
# =========================================================
class DistrictListSerializer(serializers.ModelSerializer):
    class Meta:
        model = DistrictMaster
        fields = ['id', 'state_id', 'district_name', 'is_active']
        read_only_fields = ['id', 'is_active']


# =========================================================
# TALUKA CREATE SERIALIZER
# =========================================================
class TalukaCreateSerializer(serializers.ModelSerializer):
    district_id = serializers.IntegerField()   # batch 36: was read-only, so create failed

    class Meta:
        model = TalukaMaster
        fields = ['district_id', 'taluka_name']

    def validate(self, data):
        district = DistrictMaster.objects.filter(id=data['district_id']).first()
        if not district:
            raise serializers.ValidationError({"district_id": ["District not found."]})
        # Automatically set state_id from the district
        data['state_id'] = district.state_id
        # batch 36: no second taluka with the same name (any case / spacing) in a district
        name = " ".join(str(data.get('taluka_name') or '').split())
        k = key(name)
        if k and any(key(n) == k for n in TalukaMaster.objects.filter(district=district)
                     .values_list("taluka_name", flat=True)):
            raise serializers.ValidationError({"taluka_name": ["This taluka already exists in the district."]})
        data['taluka_name'] = name
        return data


# =========================================================
# TALUKA LIST SERIALIZER
# =========================================================
class TalukaListSerializer(serializers.ModelSerializer):
    class Meta:
        model = TalukaMaster
        fields = ['id', 'state_id', 'district_id', 'taluka_name', 'is_active']
        read_only_fields = ['id', 'is_active']