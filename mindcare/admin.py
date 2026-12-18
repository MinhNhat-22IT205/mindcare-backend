from django.contrib import admin

from mindcare.models import ExpertProfile


@admin.register(ExpertProfile)
class ExpertProfileAdmin(admin.ModelAdmin):
    list_display = ('display_name', 'specialty', 'is_active')
    list_filter = ('is_active',)
    search_fields = ('display_name', 'specialty')
    def get_readonly_fields(self, request, obj=None):
        return ('user',) if obj else ()

    def formfield_for_foreignkey(self, db_field, request, **kwargs):
        if db_field.name == 'user':
            kwargs['queryset'] = db_field.related_model.objects.filter(role='user', status='active').order_by('email')
            field = super().formfield_for_foreignkey(db_field, request, **kwargs)
            field.label_from_instance = lambda user: f'{user.display_name} ({user.email})'
            return field
        return super().formfield_for_foreignkey(db_field, request, **kwargs)
