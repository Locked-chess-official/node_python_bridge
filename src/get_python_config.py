import sysconfig
import sys
major, minor = sys.version_info[:2]

def get_python_include_dir():
    """Get the Python include directory."""
    return sysconfig.get_paths()['include']

def get_python_lib_dir():
    """Get the Python library directory."""
    return sysconfig.get_config_var('LIBDIR')

def get_python_lib_file():
    """Get the Python library file name."""
    if sys.platform == 'win32':
        libname = f"python{major}{minor}.lib"
    else:
        libname = sysconfig.get_config_var('LDLIBRARY')
    return libname

def main():
    if len(sys.argv) > 1:
        if sys.argv[1] == 'include':
            print(get_python_include_dir())
        elif sys.argv[1] == 'lib':
            print(get_python_lib_dir() + ('\\' if sys.platform == 'win32' else '/') + get_python_lib_file())
        else:
            print("Unknown argument. Use 'include' or 'lib'.")
            sys.exit(1)
    else:
        print("No argument provided. Use 'include' or 'lib'.")
        sys.exit(1)
        
if __name__ == '__main__':
    main()